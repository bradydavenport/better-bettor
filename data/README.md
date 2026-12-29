# `data/` — the committed data files

Written by workflows and read by a model, usually over a raw URL (except the two
`history*.jsonl` files, which are a frozen archive):

```
https://raw.githubusercontent.com/<you>/better-bettor/main/data/<file>
```

Each file is self-describing: `_meta` carries the glossary, so a consumer needs
the file and nothing else. This README is the human version of that.

| file | what it is | written by | cadence |
|---|---|---|---|
| `nfl.json` | betting lines (moneyline / spread / total) per game | `fetch_lines.py` | daily 13:07 UTC, dispatched by cron-job.org, + every snipe + on demand |
| `nfl.csv`, `nfl.html` | rendered views of the same | `render.py` | alongside `nfl.json` |
| `usage.json` | The Odds API credit counter | `fetch_lines.py` | alongside `nfl.json` |
| `rosters.json` | starting QB + absences per team | `fetch_rosters.py` | Wed + Sat evenings ET |
| `history.jsonl` | **FROZEN** archive of the line ledger up to the Postgres cutover | nothing | never |
| `history_backfill.jsonl` | **FROZEN** pre-ledger rows rebuilt from git history | nothing | never |
| `sniped.json` | which closes have already been captured | `scripts/close_gate.py` | every snipe |

`nfl.json` is documented in the root [README](../README.md#output-shape).
The ledger, `rosters.json` and `sniped.json` are documented below.

---

## The line ledger (Postgres)

One row per **book × game × market × outcome**, written from the raw API response
on every pull, before normalization touches anything. Repeat rows with no movement
are data: they prove the line held.

`nfl.json` carries Pinnacle alone; the ledger carries all 10 books, which is the
point. It is what closing-line value is computed from.

**Neon Postgres is the source of truth and the only live copy.**

| file | role |
|---|---|
| `db/schema.sql` | the schema and the `true_closes` view, idempotent |
| `scripts/db.py` | connection + the single ingestion path |
| `scripts/db_ingest.py` | loads ledger rows from JSONL and verifies them: recovery after a failed write |
| `scripts/db_backup.py` | daily `pg_dump` + row-count manifest → GitHub Release assets |
| `scripts/db_restore_check.py` | restores a dump into an empty scratch database and matches the counts |

`DATABASE_URL` is the **direct** Neon URL (no `-pooler`). Every use here is on
the direct side of Neon's guidance: schema changes, `pg_dump`, and short
single-transaction writes. `db.py` warns if handed a pooled URL.

One table grows: `observations` holds **every** observation from every pull, not
only those where the price moved. Change-only storage was rejected: a book
restamping `last_update` without moving its price would leave no row, and change
detection races when `pull-lines` and `snipe-closes` write concurrently. A row
existing for a pull *is* the record that the book offered that market, so there is
no coverage table.

### Reading closes: only through `true_closes`

**The `true_closes` view is the only way to read a closing line.** One row per game,
book, market and outcome: the last price a closing pull saw before kickoff.

```sql
SELECT game_id, market, outcome, price, point, lead_minutes
  FROM true_closes WHERE book = 'pinnacle' ORDER BY commence_time;
```

Never take "the latest `snipe-closes` row" instead. A pull for the 4 PM games also
returns the 1 PM ones still being played, so on 2026-12-29 that query gave an
**in-play price for 130 of 192 games**. It returns later games too, so a missed close
would be answered with a line days old. The view takes only `writer = 'snipe-closes'`,
before kickoff, and at most 90 minutes before it.

- `lead_minutes` is how long before kickoff the price was seen.
- **A game that isn't there has no close**: it hasn't kicked off, it was missed, or it
  was delayed by half an hour or more *after* its close was captured (a known gap, see
  "Known items"). A market that isn't there was never posted (`alarm:partial-close` if
  it was Pinnacle's).
- `commence_time` is the API's latest word, which can drift by a few minutes. A game
  suspended and resumed another day would be judged by the later time.

Backups hold tables only. After restoring one, recreate the view:
`python3 -c "from scripts import db; db.apply_schema(db.connect())"`.

### When a write fails

The write is retried twice. If it still fails, `nfl.json` is written and committed
as usual (the credits are already spent), the rows are saved to the run's artifact
under `unwritten/`, `alarm:db-write` opens, and **the run goes red**. The sniper
keeps polling for later closes first and goes red when it exits.

Artifacts expire after 30 days. To recover:

```bash
gh run download <run-id> --dir recovered
python3 scripts/db_ingest.py $(find recovered -path '*unwritten*' -name '*.jsonl')
```

It is safe to repeat and verifies every row landed. Then close the issue by hand.

### Backups

`db-backup.yml` dumps daily, restores the dump into a throwaway server, and
publishes only if every table's row count matches. Releases are tagged by ISO week
(`db-2026-W52`) and each day replaces that week's dump, so there is one release per
week and the newest is at most about a day old. It refuses to replace a dump with
one that has fewer rows in any table: the ledger only grows, so that means data was
lost. Any failure opens `alarm:db-backup`. To restore: `gunzip -c <file> > x.dump && pg_restore -d <target>
--no-owner x.dump`, with Postgres 18 client tools.

**Backups are public.** The repo is public, so Release dumps are world-readable.
Odds data only — never bets, stakes or bankroll. `db_backup.py` enforces this
with a table allowlist and refuses to publish a dump containing anything else.

### The frozen archive

`history.jsonl` and `history_backfill.jsonl` are the ledger as it stood at the
cutover. **Nothing writes to them and nothing should**: `history.jsonl` was heading
for GitHub's 100 MB push limit. Every row is also in Postgres, which can be
rechecked at any time:

```bash
python3 scripts/db_ingest.py --verify-only data/history.jsonl data/history_backfill.jsonl
```

The backfill file holds **Pinnacle only**, because Pinnacle is the only book that
was ever pulled before the ledger existed.

Their fields, which are also the shape of an `unwritten/` file:

| field | meaning |
|---|---|
| `fetched_at` | when we pulled |
| `last_update` | the **market**-level stamp from the API (the bookmaker-level one is deprecated in v4) |
| `game_id`, `commence_time`, `home`, `away` | the game |
| `book` | API bookmaker key |
| `market` | `h2h`, `spreads` or `totals` |
| `outcome` | team name, or `Over` / `Under` |
| `price` | American odds |
| `point` | spread/total number, `null` for `h2h`. **API convention: negative = favored** — the opposite sign from `nfl.json`'s `spread` field |
| `source` | `live`, or `git_backfill` for rows reconstructed from git |
| `writer` | which workflow produced the row (`pull-lines`, `snipe-closes`, `opener`, `snipe-test`, `git_backfill`, `manual`). A pull's identity is `(writer, fetched_at)` — two writers can legitimately pull in the same second. Archive rows from before this field existed have no `writer`; Postgres stores them as `unknown`. |
| `exchange` | `true` on `kalshi` / `novig` only. Their prices are peer-to-peer and almost certainly exclude platform fees, so they are not directly comparable to a book's vig-inclusive line. **Flag only — no price is adjusted**, because that needs a fee schedule we don't have. Absent means an ordinary sportsbook. |

### `nfl.json._meta.last_pull`

Who last pulled what, carried forward on every write:

```json
{"pull-lines": ts, "pull-lines:h2h": ts, "pull-lines:spreads": ts, "pull-lines:totals": ts, "snipe-closes": ts, ...}
```

`<writer>` is that writer's last pull of anything, `<writer>:<market>` its last pull
of that market. Each writer touches only its own keys. Two things read it, both from
`origin/main` rather than a checkout that may be hours old:

- **The backup guard** (`scripts/plan_pull.py`). The backup cron skips only if every
  market it was due to pull has been pulled since it was due. Dispatched runs, the
  doorbell included, never skip.
- **The dead-man's switch** (`scripts/close_gate.py`). Opens
  `alarm:pull-lines-stale` when moneyline or spread is over 26 hours old, or totals
  over 8 days.

A reply that would empty the file doesn't get to. If `/odds` lists **no games** while
`sniped.json` has saved kickoffs in range, nothing is written, last-pull times
included. If it has games but **Pinnacle is missing from all of them**, the lines
already here are kept with their old `*_at` stamps (this emptied the file on 2026-10-19
and 2026-12-14); the pull itself still counts.

Pulls look 12 days ahead. When nothing is saved in that range but a game is within 15,
they look that far instead, for the Super Bowl. It costs nothing extra.

It has to be per writer: `_meta.fetched_at` records only whoever wrote last, so a
Sunday snipe would refresh it while the daily pull had been dead for days. And per
market: a totals-only pull would otherwise hide a day with no moneylines.

## `sniped.json` — closes already captured

Five maps. `sniped` is `{game_id: {commence_time, matchup, sniped_at}}`, keyed by Odds API event id, so
the every-15-minutes gate doesn't pull twice for the same close. Entries are
pruned 14 days after kickoff. Written **only after a pull succeeds** — marking
first would record a close as captured even when the pull failed, and a missed
close cannot be recovered later.

**A close counts as captured only if the reply has all three Pinnacle markets for that
game.** Otherwise:

- A reply listing no games is free, so it is asked for again every minute.
- A reply missing the game or some markets cost 3 credits, so at most two more pulls
  follow, 10 minutes apart: up to 6 extra credits per kickoff window.
- After the last one, a game with some Pinnacle lines is marked with
  `"partial": [missing markets]` and reported. One with none is left unmarked, so
  `alarm:missed-close` reports it after kickoff and says which other books were saved.

`tries` is where that count lives: `{game_id: {commence_time, matchup, paid, last_at,
pinnacle, other_books}}`, and `opener:<week>` for an opener. It is saved so a new run
can't start the count again. An entry leaves once its game is captured or its opener is
done, or after 14 days. A reported miss does **not** remove it: the kickoff can still
move back ahead. What counts:

- **A pull that may have been charged counts**, even when the reply was lost, the run
  crashed after it, or the game kicked off meanwhile. Nothing is taken from a lost reply.
- The count starts over only when the kickoff moves **later** by 15 minutes or more, and
  the 10-minute wait still holds. A kickoff flipping between two times gets 3 for each.
- An opener has no kickoff to end it, so each run first saves `asked_at` and `asked_by`
  (its run id), and **the loop won't pay for an opener until that is on `main`**.
- The limit can still be passed if a count never reaches `main` (the runner dies between
  paying and pushing, or pushes fail run after run) or a game is relisted under a new
  id. A close's 45-minute window ends that after 4 or 5 pulls. **An opener has no such
  end** if every run manages to save `asked_at`, pays, and then dies before saving the
  count. Either way the run goes red, unless the runner itself was lost. Pressing
  "Re-run" on a failed opener run keeps its run id, so that can pay once more too;
  leave it to the next doorbell run.
- A later game's pull covers an earlier one that has used all of its own, at no extra
  cost.

`missed` is `{game_id: {commence_time, matchup, reported_at}}` — games whose close
was never captured **and whose miss has already been reported**, so each is reported
once. A game is added only after its issue has been posted; if GitHub was down, the
next pass posts it. If the commit recording it never lands, the router still won't
repeat a game the open issue already names.

A report settles only the kickoff that was missed. If the game is then postponed by 15
minutes or more, it is watched again, its close can still be captured, and missing that
one too is reported.

`watch` is `{game_id: {commence_time, away_team, home_team, saved_at}}` — kickoffs
saved while still ahead. `/events` drops a game once it finishes, so when the
schedule is unreadable from before kickoff until after the final whistle, this is the
only evidence the close was missed. A game leaves when it is sniped or its miss is
posted, **never by age**. Rules:

- `/events` beats the saved time whenever it lists the game, so a flexed kickoff is
  not a miss. Moves under 15 minutes are not saved; kickoffs drift that much.
- A game that vanished but whose matchup is listed under a new id within 4 days was
  postponed (`moved_to`), and is judged under the new id.
- An empty `/events` while saved games are still ahead is an outage, not an empty
  schedule.

After a rejected push the maps are merged (`close_gate.merge_docs`), never replaced.
Ours come from `ORIG_HEAD`, the commit the reset abandoned, so only what was really
committed is replayed and a rehearsal's scratch marks cannot leak in.

`opener` is the per-week record of the **next-week line opener**, keyed on the
**Sunday's** ISO week:

```json
"opener": {"2026-W42": {"sunday": "2026-10-18",
                        "last_sunday_kickoff": "2026-10-19T00:20:00Z",
                        "fire_at": "2026-10-19T04:20:00Z",
                        "games": 12,
                        "triggered_at": "2026-10-19T04:21:00Z"}}
```

NFL lines for the next week open after the current Sunday's last game, so the
opener is **event-gated, not a cron**: the last Sunday kickoff in
`America/New_York` plus 4 hours. DST transitions, a flexed SNF and overtime all
move it automatically.

Two details that look like detail and are not:

- **The key is the Sunday's ISO week, not the firing day's.** Sunday is the last
  day of an ISO week, so Sunday 2026-10-18 is `2026-W42` while the Monday the
  opener fires on is `2026-W43`. Keying off "now" would let it fire twice.
- **`fire_at` is saved before those games disappear.** `/events` drops a game
  once it finishes — measured 2026-10-15: zero of 28 events had a kickoff in the
  past. So at "SNF + 4h" there is no Sunday game left to compute from, and a gate
  that recomputed at fire time would never fire at all. Every run while the Sunday
  is still ahead records `fire_at`; the gate then fires off the saved value.

An opener pull writes `writer=opener` and **never marks games as sniped**. If it
did, the close gate would skip them and a whole week of closing lines would be
lost to a feature meant to add data.

**An opener is done when any one book has lines for at least half of next week's
listed games.** Pinnacle is not required: it posts late, and had 53-81% of next week at
the openers of 2026, when several other books had all of it. Next week runs Tuesday to
Monday ET, or the week after when that one is empty, as before the Super Bowl. If the
schedule lists nothing in either, there is nothing to check and the opener is done.
Otherwise the retry limits are a close's, except that empty replies stop after 45
minutes. Then the week is marked `incomplete`, reported once, and left.

### Old loop, new scripts

A sniper's loop is fixed when its job starts, up to 5.5 hours before it ends. If its
push is rejected it does `git reset --hard origin/main`, so from then on that **old
loop runs whatever scripts are on `main`**. This happens most Sundays. So any new
behaviour in `close_gate.py` that needs the loop's cooperation is behind an optional
flag, and leaving the flag out must behave as before. `TestOldLoopNewScripts` checks
it. The other way round cannot happen on `main`.

### Known items

- **Known gap: a game delayed after its close was captured.** Once a game is in
  `sniped` it is never pulled again, whatever happens to its kickoff. If the kickoff
  then moves far enough that the captured price is more than 90 minutes before it
  (about 30 minutes or more of delay), `true_closes` leaves the game out, and **no
  alarm says so**. It had not happened in 192 games as of 2026-12-29. Deferred
  deliberately, to be planned on its own: the likely fix is that a capture settles only
  the kickoff it was for, as a reported miss already does.
- **`pull-rosters` cron times are fixed-UTC and drift an hour at DST.**
  `0 1 * * 4` / `0 1 * * 0` were chosen as "Wed/Sat evening ET, after injury
  reports are filed": Sat 21:00 EDT becomes Sat 20:00 EST. Both are still after
  the 16:00 ET Saturday elevation deadline, so it works — the margin just narrows
  from 5h to 4h. Deferred deliberately: the real fix is the same event-gating
  pattern used for the opener (trigger off the ESPN calendar's report deadlines
  rather than a clock), not hand-tuning a cron twice a year. Every other
  fixed-UTC cron is mid-morning or deliberately away from a slate, so its drift
  is immaterial.

## Alarms

These open a GitHub issue rather than just annotating a log, because
nobody reads a green run's log:

| label | fixed title | kind |
|---|---|---|
| `alarm:odds-api-key` | `[alarm] the Odds API key is missing or rejected` | condition — auto-closes on the first call the API accepts |
| `alarm:odds-credits` | `[alarm] out of Odds API credits` | condition — auto-closes on the next good **pull** (`/events` is free, so it proves nothing) |
| `alarm:events-down` | `[alarm] the Odds API schedule is unreachable` | condition — opens after 15 unbroken minutes, auto-closes on the first good reply |
| `alarm:odds-empty` | `[alarm] the Odds API is returning no odds` | condition — `/odds` lists no games though some are coming up. Opens after 5 minutes in the sniper, or three tries a minute apart in `pull-lines` (whose run then fails, so the late backup tries again). Auto-closes on the next pull that returns games |
| `alarm:run-failed-<workflow>` | `[alarm] <workflow> runs are failing` | condition — auto-closes on the next clean run. Silent if one of the others already explains the failure |
| `alarm:pull-lines-stale` | `[alarm] pull-lines has stopped pulling` | condition — auto-closes |
| `alarm:book-missing-<book>` | `[alarm] book returning 0 games: <book>` | condition — auto-closes, one label per book. Pinnacle's opens only from a closing pull, and an opener opens none: books post late |
| `alarm:db-backup` | `[alarm] the odds database backup is failing` | condition — auto-closes |
| `alarm:db-write` | `[alarm] ledger rows did not reach Postgres` | **event — never auto-closes** |
| `alarm:missed-close` | `[alarm] closing line missed` | **event — never auto-closes** |
| `alarm:partial-close` | `[alarm] closing line only partly captured` | **event — never auto-closes** |
| `alarm:opener-incomplete` | `[alarm] next week's opening lines are incomplete` | **event — never auto-closes** |

Conditions comment at most once per day while firing and close themselves with a
recovery comment when fixed. A second trip later opens a *new* issue.

A missed close is an event, not a condition: the line is gone and there is nothing
to recover, so those issues stay open until you close them, and each game is
reported once with no throttle.

Coverage **warnings** (a book below its own baseline but still present) stay
annotations only — normal book-by-book variance is not worth a notification.

Most of these leave the run green: `::error::` annotations don't fail a job, and
the router always exits 0. The two database alarms fail it, and so does a pull the
API refuses.

**An alarm that was detected must reach an issue.** `close_gate.py` writes its alarms
file on every exit, crashes included, and the sniper routes it before acting on
anything else. Issue text never quotes the API or an HTTP error: issues are public,
Actions masks secrets only in logs, and those errors contain the key.

Not covered: GitHub itself being down, a failed checkout (the alarm script isn't there
yet; the run goes red), and a job GitHub cancels at its 6-hour cap.

`.github/workflows/test-alarm.yml` is a manual
`workflow_dispatch` that opens and then closes a `[test]` issue, to confirm the
channel still works.

---

## `rosters.json` — weekly personnel

Answers one question the lines data cannot: **who is actually playing.** Models
consuming `nfl.json` had no personnel data at all, which left anything reasoning
on top of them recalling starters from memory. This file replaces that recall.

Deliberately not a 53-man roster. The signal is starters and absences; a bloated
file is worse than a small one here. Team keys are the same abbreviations
`nfl.json` uses, so the two files join on team directly.

### Sources

Both free, keyless, no account:

- **QB1** — the [nflverse-data `depth_charts`
  release](https://github.com/nflverse/nflverse-data/releases/tag/depth_charts),
  `depth_charts_<season>.csv.gz`. Snapshot-shaped (a `dt` column, not `week`),
  rewritten about twice a day. Because one file carries every prior snapshot,
  `changed_from_last_week` is a real diff rather than a guess.
- **OUT / DOUBTFUL / IR** — ESPN's public injuries JSON. One call covers all 32
  teams with per-player report timestamps. Undocumented and unversioned: when it
  changes shape the fetcher writes nulls and says so in `_meta.degraded`, it does
  not fall back to stale data.

nflverse is the preferred source generally, but its `injuries` export carries
game-status designations only — no IR/PUP rows and no return dates. It *is* used
for injuries when backfilling a past week (`--week`), where it wins outright:
ESPN's endpoint is live-only, nflverse keeps every past week's official report.

### Shape

```json
{
  "_meta": {
    "fetched_at": "2026-09-20T03:18:09Z",
    "source": "nflverse depth_charts (QB) + ESPN injuries (OUT/DOUBTFUL/IR)",
    "sources": { "qb": {...}, "injuries": {...} },
    "season": 2026, "week": 2, "is_backfill": false,
    "team_count": 32, "teams_missing_qb": [], "unmapped_source_teams": [],
    "degraded": [], "notes": "..."
  },
  "teams": {
    "ATL": {
      "qb": {
        "name": "Michael Penix Jr.", "changed_from_last_week": true,
        "previous_name": "Tua Tagovailoa", "status": "Out",
        "as_of": "2026-09-19T11:56:08Z"
      },
      "out": [
        {"name": "Billy Bowman Jr.", "pos": "CB", "reason": "Achilles",
         "as_of": "2026-09-18T23:03Z"}
      ],
      "doubtful": [
        {"name": "Tua Tagovailoa", "pos": "QB", "reason": "Oblique (Strain)",
         "as_of": "2026-09-18T17:41Z"}
      ],
      "ir": [
        {"name": "Cameron Williams", "pos": "OL", "status": "Injured Reserve",
         "reason": "Ankle", "eligible_week": 5,
         "expected_return": "2026-10-11", "as_of": "2026-09-12T20:59Z"}
      ],
      "updated_at": "2026-09-20T03:18:09Z"
    }
  }
}
```

### Fields

**`_meta`**

| field | meaning |
|---|---|
| `fetched_at` | when the *current content* was first observed — not when the script last ran. The file is only rewritten on change (see below); the workflow run log is the record of checks. |
| `source` / `sources` | per-field provenance, including each upstream's own snapshot timestamp |
| `season`, `week` | the regular-season week this content describes |
| `is_backfill` | true when `--week` targeted a past week; `ir` is then empty for want of a historical source |
| `teams_missing_qb` | teams whose QB1 came back null. Empty is the healthy state. |
| `unmapped_source_teams` | upstream team codes that did not normalize — **rows under these were dropped.** Non-empty means a source changed its spelling and `TEAM_ALIASES` needs an entry. |
| `degraded` | plain-English list of what is missing this run and why. Empty is the healthy state. |
| `notes` | the same glossary, inline, for a consumer holding only the file |

**`teams.<ABBR>.qb`** — null when no source reported one.

| field | meaning |
|---|---|
| `name` | the depth-chart QB1 at `as_of`. **A depth chart, not a confirmed start.** |
| `changed_from_last_week` | vs. the newest snapshot ≥6 days older. `null` = no comparable earlier snapshot, which is *not* the same as `false`. |
| `previous_name` | who held the slot before — populated only when `changed_from_last_week` is true |
| `status` | that player's own injury designation. `null` = not on the report at all; `"Active"` = on the report but cleared; anything else means **the charted QB1 may not take the first snap.** Always read this alongside `name`. |
| `as_of` | timestamp of the depth-chart snapshot the name came from |

**`out` / `doubtful`** — official game-status designations, `{name, pos, reason, as_of}`.
Questionable is deliberately excluded as too noisy to act on.

**`ir`** — roster-move absences, `{name, pos, status, reason, eligible_week, expected_return, as_of}`.
`status` is the source's own wording (`"Injured Reserve"`, PUP, etc.), kept verbatim so a
designation nobody has seen before shows up instead of vanishing. `eligible_week` is derived
from `expected_return` and is an **estimate, not an official designation** — null when that
date is missing, falls inside the current week (the source reuses the next game date as a
placeholder), or lands outside the regular season. A null `eligible_week` beside a populated
`expected_return` means the return is not expected this season.

**`updated_at`** — when *that team's block last changed*, carried forward untouched
otherwise. A four-day-old stamp means four days without reported movement, **not** a failed
pull. This is how you tell stale from quiet.

### Two rules this file is built on

**Never fabricate.** Every null means the source did not report it. Nothing is
inferred, and nothing is carried over from a model's memory — guessed personnel
data is the failure this file exists to eliminate. If both sources fail the
script exits without writing rather than leave behind a file of nulls that looks
like real data.

**Commit only on change.** `rosters.json` is rewritten only when a team's block
actually differs, so `git log data/rosters.json` reads as a changelog of
personnel movement instead of a cron heartbeat:

```bash
git log --oneline data/rosters.json     # data: rosters wk2 — ATL, PHI
```

### Running it by hand

```bash
python fetch_rosters.py                        # current week -> data/rosters.json
python fetch_rosters.py --week 1               # backfill week 1 (no IR data)
python fetch_rosters.py --dry-run --out -      # print, write nothing
python -m unittest test_rosters -v             # abbreviation + null-safety tests
```

### Team abbreviations

`rosters.json` and `nfl.json` use one set of 32 abbreviations; `test_rosters.py`
asserts they match `fetch_lines.py`'s map, so the join cannot silently break.
Both upstreams disagree with that set in exactly one place each — normalized in
`TEAM_ALIASES`:

| source | writes | we write |
|---|---|---|
| nflverse | `LA` | `LAR` |
| ESPN | `WSH` | `WAS` |

`JAC`/`JAX` and `AZ`/`ARI` are the other usual suspects; both feeds already
agree with us there today, but the map and its tests cover them, along with
relocations (`STL`, `SD`, `OAK`) and PFR-style codes (`GNB`, `KAN`, `NWE`).
