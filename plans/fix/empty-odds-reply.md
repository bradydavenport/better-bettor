# Plan: empty /odds replies, rehearsal check, true-closes view

Approved 2026-12-29. Branch `fix/empty-odds-reply`. This repo is public: no keys,
personal details or bets in this file. Delete it when the work is finished.

## Closes (snipe-closes)

1. **Mark per game.** A game counts as captured only if the reply has Pinnacle's
   h2h, spreads and totals for it.
2. **Retry limits.** An empty reply is free, so retry every minute. A reply missing
   some games or markets costs 3 credits: at most two more pulls, 10 minutes apart,
   per kickoff window (up to 6 extra credits). The count is saved in the state file,
   so a new run can't restart it.
3. **After the last try.** Some Pinnacle lines: marked partial and reported through
   a new `alarm:partial-close`, which stays open until closed by hand. None: left
   unmarked, so the missed-close alarm fires. That issue says which other books'
   closes were saved.

## Never overwrite good data

4. An empty reply when games are expected leaves `nfl.json` and the last-pull time
   alone. "Expected" comes from the saved kickoffs (`watch`), so the offseason stays
   quiet.
5. New `alarm:odds-empty`. Opens after 5 minutes in the sniper, or three tries one
   minute apart in pull-lines, whose run then fails so the late backup tries again.
   Closes on the next good pull.

## Opener

6. Marked done when any ONE book has lines for at least half of next week's
   scheduled games. **Pinnacle is not required.**
   - Same retry limits as a close, then reported once and stopped.
   - Skipped when the schedule lists no later games.
   - Missing Pinnacle games are normal at the opener: no paid retry, no alarm. Same
     for pull-lines. Only closes require Pinnacle.
   - Check the rule against every past opener pull in Postgres and show the results.
     All should pass unless one really was bad.
   - Test the playoffs: short slates, and the two-week gap before the Super Bowl.

## Rehearsal check

7. No false failure when a rehearsal runs on a branch, and no false pass once a leak
   has been pushed: fail if any commit the run made touched `data/sniped.json`.

## True-closes view

8. Latest `snipe-closes` row before kickoff per game, book, market and outcome, with
   lead time. Only games that have kicked off, and only lead times of 90 minutes or
   less. Documented as the only way to read closes.
   - Test that a pull taken during a game never shows up in it.
   - Test on a throwaway local Postgres. Ask before creating it on Neon.

## Other tests

Empty reply, one game missing, one market missing, recovery on a retry, the credit
limit across runs, offseason, an old loop with new scripts.

## Rules while building

- Stub the API. Ask before any real pull, any dispatch that spends credits, and any
  write to Neon.
- Run the reviewer and include its findings. Don't merge.

## Timing

- Finished and reviewed by Monday 2027-01-04. Merge planned for Tuesday 2027-01-05,
  not before: Thursday's closing pull has to prove the muted-alarms change first.
- The report includes how Thursday's, Saturday's and Sunday's closes went on the
  current code, and a go or no-go for Tuesday with no sniper live.
