"""
last_pull.py — `_meta.last_pull` in data/nfl.json: who last pulled which market.

A flat map. `<writer>` is that writer's last pull of anything; `<writer>:<market>`
is its last pull of that market, which is what the pull-lines guard and the
dead-man's switch need: a totals-only pull must not vouch for the moneylines.
Flat, so replay_outputs.py's newest-per-key merge covers both.

Stdlib only: close_gate.py imports this.
"""

import json
import subprocess
import time

MARKETS = ("h2h", "spreads", "totals")


class OriginError(RuntimeError):
    """origin/main could not be read, so nothing is known about its state."""


def key(writer, market):
    return f"{writer}:{market}"


def by_market(last, writer):
    """{market: stamp} for this writer; a market it never pulled is absent.

    A map from before these keys existed holds only `<writer>`, and that stamp is
    then the best knowledge there is for every market.
    """
    got = {m: last[key(writer, m)] for m in MARKETS if last.get(key(writer, m))}
    if not got and last.get(writer):
        return {m: last[writer] for m in MARKETS}
    return got


def record(last, writer, markets, at):
    """`last` with this pull added. Every other writer and market is untouched."""
    return {**last,
            **{key(writer, m): t for m, t in by_market(last, writer).items()},
            writer: at,
            **{key(writer, m): at for m in markets}}


def read_origin(path, attempts=3, delay=2, cwd=None):
    """The JSON file at `path` on origin/main right now. Raises OriginError.

    A checkout is frozen when its job is triggered: a queued pull-lines run cannot
    see the pull it queued behind, and a sniper lives for 5.5 hours. A failed fetch
    is an error, never a quiet fall back to an older copy.
    """
    why = ""
    for attempt in range(attempts):
        if attempt:
            time.sleep(delay)
        try:
            # --refmap= : fetch without moving origin/main. A snipe rehearsal ends
            # by diffing against that ref and must not see other runs' commits.
            for cmd in (["git", "fetch", "-q", "--refmap=", "origin", "main"],
                        ["git", "show", f"FETCH_HEAD:{path}"]):
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=20,
                                   cwd=cwd)
                if r.returncode != 0:
                    raise OriginError(r.stderr.strip()[:200] or "git failed")
            return json.loads(r.stdout)
        except (OriginError, OSError, ValueError, subprocess.SubprocessError) as e:
            why = f"{type(e).__name__}: {e}"
    raise OriginError(why)
