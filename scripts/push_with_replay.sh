#!/usr/bin/env bash
# Push HEAD to origin/main, replaying this run's outputs if another workflow got
# there first. Extracted from inline YAML because the snipe poller can commit
# several times in one job and needed the same logic each time.
#
# Not a rebase: that conflicts on nfl.json and sniped.json. reset-plus-replay
# cannot conflict at all.
# 3 pushes, 2 replays — no replay after the final attempt.
set -uo pipefail

OUT="${RUNNER_TEMP:-/tmp}/out"
MSG="${1:-data: update}"

for attempt in 1 2 3; do
  if git push; then
    exit 0
  fi
  echo "push $attempt rejected"
  [ "$attempt" = 3 ] && break
  git fetch origin
  # The push may have LANDED and only reported failure.
  if git merge-base --is-ancestor HEAD origin/main; then
    echo "our commit is already on origin — the push did land"
    exit 0
  fi
  git reset --hard origin/main || exit 1
  # sniped.json needs no argument: replay_outputs.py takes it from the commit the
  # reset just left. That is what we tried to push, and nothing else: a rehearsal's
  # scratch marks were never committed, so they cannot leak into the real file.
  ARGS=()
  [ -f "$OUT/nfl.json"        ] && ARGS+=(--nfl   "$OUT/nfl.json")
  [ -f "$OUT/usage.json"      ] && ARGS+=(--usage "$OUT/usage.json")
  # A rehearsal has nothing true to say about real closes.
  [ "${TEST_MODE:-}" = "true" ] && ARGS+=(--no-state)
  # ${ARGS[@]+...}: an empty array is "unbound" to set -u in older bash.
  if ! python3 scripts/replay_outputs.py ${ARGS[@]+"${ARGS[@]}"}; then
    echo "::error::the replay failed; not pushing a partial result"
    # Back to our commit, or the next attempt would have nothing to push and "work".
    git reset -q --hard ORIG_HEAD
    exit 1
  fi
  git add data/nfl.json data/usage.json data/sniped.json 2>/dev/null || true
  if git diff --cached --quiet; then
    echo "nothing left to commit after replay"
    exit 0
  fi
  git commit -q -m "$MSG (replay $attempt)"
done
cp data/sniped.json "$OUT/" 2>/dev/null || true
echo "::error::could not push after 3 attempts; this run's outputs are in the uploaded artifact"
exit 1
