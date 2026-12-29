"""
close_gate.py — decide whether right now is a closing-line moment.

Runs on a */15 cron all week. Almost every run is a no-op: it asks the free
/events endpoint when the next kickoffs are, finds nothing imminent, and exits
without spending a credit, writing a file, or producing a commit. Only when a
game is about to start does it open the gate and let the workflow pull.

    python3 scripts/close_gate.py                 # decide (writes nothing)
    python3 scripts/close_gate.py --mark          # after a successful pull

Stdlib only, on purpose. The no-op path is the overwhelmingly common one, so it
must not need `pip install` — the workflow runs this step on the runner's
preinstalled python3 and installs dependencies only once the gate opens.

WHY /events AND NOT nfl.json
----------------------------
nfl.json is Pinnacle-only and written with --drop-empty, so a game Pinnacle has
not listed is simply absent from it. That is not hypothetical: at the
2026-09-28T02:12Z pull, /events had 16 games and nfl.json kept 12, and all four
missing games were ones Pinnacle had not priced while 7-9 other books had. A gate
reading nfl.json would never snipe those closes at all.

/events is book-independent and free: the docs say "This endpoint does not count
against the usage quota", and a real response confirms it (x-requests-last: 0,
used unchanged). It is also immune to flex scheduling, which a cached local
schedule would not be.

THE GATE
--------
Open when any game kicks off within --window minutes and has not been sniped.
Never open once a game has started: an in-play line is not the close.

MARKING
-------
One pull returns every game in the response, so it captures the close for every
game kicking off at roughly the same time. Those all get marked, otherwise a
Sunday slate would burn a separate pull per kickoff minute.

The horizon is anchored to the EARLIEST game that opened the gate, plus --grace
minutes — not to `now`. Anchoring to an absolute kickoff time keeps --mark
deterministic even though it runs a minute or two after the decision.

Marking is deliberately a SEPARATE invocation, run only after the pull
succeeds. If the gate marked games up front and the pull then failed, that close
would be recorded as captured and never retried — the one outcome worth engineering
against, because a missed close cannot be recovered later.
"""

import argparse
import http.client
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import odds_api  # noqa: E402
from scripts.last_pull import MARKETS, OriginError, by_market, read_origin  # noqa: E402
from scripts.odds_api import ApiError  # noqa: E402

EVENTS_URL = "https://api.the-odds-api.com/v4/sports/{sport}/events"
DEFAULT_STATE = "data/sniped.json"
PRUNE_DAYS = 14
MISS_LOOKBACK_HOURS = 6

# A game that starts and finishes while /events is unreadable is never listed
# again, so its kickoff is saved while it is still ahead. See find_misses().
WATCH_MOVE_MIN = 15               # kickoffs drift a few minutes; don't commit that
RELIST_DAYS = 4                   # same matchup, new id: a postponement. A playoff
                                  # rematch is at least 6 days later.
# Continuous /events failure before it pages. The close window is 45 minutes, so
# this leaves 30 when an outage starts just as one opens.
OUTAGE_PAGE_MIN = 15
# What a pull must bring back before a close counts as captured. Several other books
# always have the game; Pinnacle is the one closes are graded against.
CLOSE_BOOK = "pinnacle"
PAID_TRIES = 3                    # the first pull and two more, 3 credits each
RETRY_MIN = 10                    # between paid pulls for the same game
LAST_CALL_MIN = RETRY_MIN + 2     # closer to kickoff than this, another won't fit
OPENER_EMPTY_MIN = 45             # an opener has no kickoff to stop at
KEY_RETRIES = 3                   # one 401 can be a fault at their end

# ---- opener gate -------------------------------------------------------- #
# NFL lines for the next week open after the current Sunday's last game. The
# trigger is the GAME, not a clock: a fixed UTC cron would need hand-editing at
# every DST transition, and would still be wrong for a flexed SNF.
#
# America/New_York via zoneinfo, never a fixed offset. zoneinfo decides only
# which ET CALENDAR DAY a kickoff belongs to; every comparison and the +4h are
# absolute arithmetic on aware datetimes. Mixing those up — doing +4h on a naive
# local time — is the DST bug this exists to avoid.
#
# WHY fire_at IS PERSISTED, and this is load-bearing, not defensive:
# /events DROPS a game once it has finished. Measured 2026-10-15: zero of 28
# events had a kickoff in the past, the earliest was +23.3h, and four games our
# own ledger recorded days earlier were absent. So at "SNF + 4h" the Sunday
# games are GONE from /events and "the last Sunday kickoff" is empty — a gate
# that recomputed at fire time would never fire, ever. Instead every run while
# the Sunday is still ahead saves that week's fire_at, and the gate fires off
# the saved value.
OPENER_AFTER_H = 4
ET_ZONE = "America/New_York"

# How far ahead a poller is willing to wait. GitHub caps a job at 6h, so this
# leaves headroom to finish the last pull and commit before being killed.
POLL_LOOKAHEAD_MIN = 330          # 5.5h
DOORBELL_MAX_GAP_MIN = 45
GAMEDAY_AHEAD_H = 12
GAMEDAY_BEHIND_H = 6


def _api_key():
    """ODDS_API_KEY from the environment, falling back to .env.

    Parsed by hand rather than with python-dotenv: this script is stdlib-only so
    the no-op path needs no `pip install`, and CI runs it before dependencies
    exist. In Actions the key arrives as an env var and .env is never present.
    """
    key = (os.getenv("ODDS_API_KEY") or "").strip()
    if key:
        return key
    env = Path(__file__).resolve().parent.parent / ".env"
    try:
        for line in env.read_text().splitlines():
            line = line.strip()
            if line.startswith("ODDS_API_KEY"):
                _, _, val = line.partition("=")
                return val.strip().strip('"').strip("'") or None
    except OSError:
        pass
    return None


def _ssl_context():
    """A verifying SSL context that works on CI and on a local macOS python.

    Linux runners trust the system store, so the default context is fine there.
    python.org macOS builds ship no system trust for urllib, so a local run dies
    with CERTIFICATE_VERIFY_FAILED. certifi is already present transitively (via
    requests) but is imported optionally so this file keeps working with nothing
    installed, which is the whole point of the stdlib-only gate.
    """
    try:
        import ssl

        import certifi
        return ssl.create_default_context(cafile=certifi.where())
    except Exception:      # noqa: BLE001 - fall back to the system default
        return None


def _now():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s):
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def fetch_events(sport, api_key):
    url = EVENTS_URL.format(sport=sport) + "?" + urllib.parse.urlencode(
        {"apiKey": api_key})
    req = urllib.request.Request(url, headers={"User-Agent": "better-bettor/close-gate"})
    try:
        with urllib.request.urlopen(req, timeout=30, context=_ssl_context()) as r:
            cost = r.headers.get("x-requests-last")
            if cost not in (None, "0"):
                # /events is documented free. If that ever changes, say so loudly
                # rather than quietly burning a credit every 15 minutes.
                print(f"::warning::/events charged {cost} credit(s) this call — it is "
                      f"documented as free. A */15 cron makes this expensive; "
                      f"revisit the gate's schedule source.")
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except (OSError, http.client.HTTPException):
            body = b""
        raise odds_api.from_response(e.code, body) from None
    # URLError and timeouts are OSErrors; a connection dropped mid-reply is an
    # HTTPException or a bare ConnectionResetError, which used to crash the gate.
    except (OSError, http.client.HTTPException, ValueError) as e:
        raise odds_api.from_exception(e) from None


def read_schedule(sport, tries=KEY_RETRIES, delay=5):
    """The /events list, or ApiError. A rejected key is retried before it counts."""
    key = _api_key()
    if not key:
        raise odds_api.missing_key()
    for attempt in range(1, tries + 1):
        try:
            events = fetch_events(sport, key)
            break
        except ApiError as e:
            if e.kind not in odds_api.KEY_KINDS or attempt == tries:
                raise
            print(f"[note] {e.what}; trying again ({attempt}/{tries})",
                  file=sys.stderr)
            time.sleep(delay)
    if not isinstance(events, list) or not all(isinstance(e, dict) for e in events):
        raise ApiError(odds_api.DOWN, "a reply that is not a list of games")
    return events


def load_state_ref(ref):
    """The whole state document as committed at `ref`, or {}.

    A poller lives for hours, and a queued run checks out the commit it was queued
    on, so either can be missing snipes, reported misses and saved kickoffs that
    another run has pushed. Only this read sees them.
    """
    import subprocess
    try:
        f = subprocess.run(["git", "fetch", "-q", "origin"], capture_output=True,
                           timeout=60)
        if f.returncode != 0:
            print("::warning::could not fetch origin; using the last copy of the snipe "
                  "state this job has")
        r = subprocess.run(["git", "show", ref], capture_output=True, text=True,
                           timeout=60)
        doc = json.loads(r.stdout) if r.returncode == 0 else {}
    except Exception:                          # noqa: BLE001
        return {}
    return doc if isinstance(doc, dict) else {}


def load_state(path):
    try:
        doc = json.loads(Path(path).read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return (doc.get("sniped") or {}) if isinstance(doc, dict) else {}


def _et():
    from zoneinfo import ZoneInfo
    return ZoneInfo(ET_ZONE)


def iso_week_key(d):
    """ISO year-week of a date, e.g. '2026-W42'.

    Keyed on the SUNDAY's own ISO week, never on `now`. Sunday is the last day
    of an ISO week, so Sunday 2026-10-18 is W42 while the Monday the gate
    actually fires on, 10-19, is W43 — keying off `now` would record the wrong
    week and let the opener fire twice.
    """
    iy, iw, _ = d.isocalendar()
    return f"{iy}-W{iw:02d}"


def sunday_slates(events, tz=None):
    """{ET Sunday date: [kickoffs]} for every Sunday present in `events`.

    Grouped by ET calendar date, not UTC: a 20:20 ET Sunday kickoff is 00:20Z
    MONDAY, so grouping by UTC date would file SNF under Monday and make "the
    last Sunday game" the 16:25 ET one instead.
    """
    tz = tz or _et()
    out = {}
    for e in events or []:
        k = _parse(e.get("commence_time"))
        if not k:
            continue
        local = k.astimezone(tz)
        if local.weekday() == 6:                 # Sunday
            out.setdefault(local.date(), []).append(k)
    return {d: sorted(v) for d, v in out.items()}


def plan_openers(events, now, opener, after_h=OPENER_AFTER_H, tz=None):
    """Record fire_at for each visible Sunday whose last kickoff is still ahead.

    Recomputes while the Sunday is in the future, so a flexed SNF moves the fire
    time with no code change. Freezes once the last kickoff has passed, because
    from then on /events no longer has those games to compute from.

    Returns (opener, changed).
    """
    opener = dict(opener or {})
    changed = False
    for d, kicks in sunday_slates(events, tz).items():
        key = iso_week_key(d)
        last = kicks[-1]
        rec = opener.get(key) or {}
        if rec.get("triggered_at"):
            continue                              # already fired; never revise
        if now >= last:
            continue                              # too late to trust /events
        fire_at = last + timedelta(hours=after_h)
        new = {"sunday": d.isoformat(),
               "last_sunday_kickoff": _iso(last),
               "fire_at": _iso(fire_at),
               "games": len(kicks),
               "computed_at": _iso(now)}
        if {k: rec.get(k) for k in ("last_sunday_kickoff", "fire_at", "games")} != \
           {k: new[k] for k in ("last_sunday_kickoff", "fire_at", "games")}:
            opener[key] = new
            changed = True
    return opener, changed


def opener_due(opener, now):
    """(week_key, record) for an opener whose fire_at has passed, else (None, None)."""
    for key in sorted(opener or {}):
        rec = opener[key]
        if rec.get("triggered_at"):
            continue
        fa = _parse(rec.get("fire_at"))
        if fa and now >= fa:
            return key, rec
    return None, None


def load_opener(path):
    """The per-week opener map from the committed state file."""
    try:
        doc = json.loads(Path(path).read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return (doc.get("opener") or {}) if isinstance(doc, dict) else {}


def load_missed(path):
    """game_ids whose miss has already been REPORTED.

    A missed close is an event, not a condition: it never recovers, so the alarm
    must go out exactly once. The gate's 6-hour lookback would otherwise re-report
    the same game on all 24 runs inside that window.
    """
    try:
        doc = json.loads(Path(path).read_text())
    except (FileNotFoundError, ValueError):
        return {}
    return (doc.get("missed") or {}) if isinstance(doc, dict) else {}


STATE_MAPS = ("sniped", "missed", "opener", "watch", "tries")


def state_of(doc):
    """The five maps of a state document, each a dict whatever the file held."""
    doc = doc if isinstance(doc, dict) else {}
    return {m: dict(doc.get(m) or {}) for m in STATE_MAPS}


def load_doc(path):
    try:
        return state_of(json.loads(Path(path).read_text()))
    except (FileNotFoundError, ValueError):
        return state_of({})


def merge_docs(ours, theirs):
    """Both sides' knowledge, for two copies of the state that drifted apart.

    Used by the gate (this checkout + origin/main) and by replay_outputs.py after a
    rejected push. Snipes and reported misses only accumulate, earliest first. An
    opener that has fired stays fired. For a saved kickoff, the newest save wins.
    """
    ours, theirs = state_of(ours), state_of(theirs)
    out = state_of({})

    def pick(m, better):
        for k in {**theirs[m], **ours[m]}:
            a, b = ours[m].get(k), theirs[m].get(k)
            out[m][k] = (a if b is None else b if a is None else
                         a if better(a, b) else b)

    def fired_or_newer(a, b):
        fa, fb = a.get("triggered_at"), b.get("triggered_at")
        if fa or fb:
            return bool(fa) and (not fb or fa <= fb)
        return (a.get("computed_at") or "") >= (b.get("computed_at") or "")

    def whole_then_earlier(a, b):
        return ((bool(a.get("partial")), a.get("sniped_at") or "")
                < (bool(b.get("partial")), b.get("sniped_at") or ""))

    def more_tries(a, b):
        ka, kb = _parse(a.get("commence_time")), _parse(b.get("commence_time"))
        if ka and kb and not (live_try(a, kb) and live_try(b, ka)):
            return ka > kb                          # the kickoff moved between them
        return ((a.get("paid") or 0, a.get("last_at") or "")
                >= (b.get("paid") or 0, b.get("last_at") or ""))

    def last_missed(a, b):
        ka, kb = _parse(a.get("commence_time")), _parse(b.get("commence_time"))
        if ka and kb and ka != kb:                  # postponed, then missed again
            return ka > kb
        return (a.get("reported_at") or "") < (b.get("reported_at") or "")

    pick("sniped", whole_then_earlier)
    pick("missed", last_missed)
    pick("opener", fired_or_newer)
    pick("watch", lambda a, b: (a.get("saved_at") or "") >= (b.get("saved_at") or ""))
    pick("tries", more_tries)
    out["watch"] = unresolved(out["watch"], out["sniped"], out["missed"])
    out["tries"] = open_tries(out["tries"], out["sniped"], out["opener"])
    return out


def moved_on(miss, kickoff, slack=0):
    """True when a game reported missed now kicks off more than `slack` minutes after
    the kickoff that was missed: it was postponed, and its close can still be had."""
    was = _parse((miss or {}).get("commence_time"))
    return bool(was and kickoff and kickoff > was + timedelta(minutes=slack))


def unresolved(entries, sniped, missed):
    """Entries whose game is neither captured nor lost. A reported miss settles only
    the kickoff it was for, so a postponed game's entries outlive it."""
    return {k: v for k, v in entries.items() if k not in sniped
            and (k not in missed or moved_on(missed[k], _parse(v.get("commence_time"))))}


def opener_key(week):
    return f"opener:{week}"


def open_tries(tries, sniped, opener):
    """Tries whose game is not captured, or whose opener is not done.

    A reported miss does not remove them. Its kickoff can move back ahead of us, and a
    lost count means paying for the same game again on every pass."""
    done = {opener_key(w) for w, r in opener.items() if r.get("triggered_at")}
    return {k: v for k, v in tries.items() if k not in sniped and k not in done}


_KEEP = object()        # "leave this map as it is on disk"


def save_state(path, sniped=_KEEP, now=None, missed=_KEEP, opener=_KEEP,
               watch=_KEEP, tries=_KEEP):
    """Write the state file, MERGING: a map you do not pass is read from disk.

    This used to default each map to None, which silently erased it. Every
    successful close snipe called save_state(path, sniped, now) and so wiped both
    the missed-close record and the opener's saved fire_at — the opener never
    fired, and a reported miss could be re-reported. The missed map is usually
    empty, which is why that half went unnoticed for weeks.

    Defaulting to "keep" rather than "clear" makes the dangerous case the one you
    have to ask for.
    """
    now = now or _now()
    if sniped is _KEEP:
        sniped = load_state(path)
    if missed is _KEEP:
        missed = load_missed(path)
    if opener is _KEEP:
        opener = load_opener(path)
    if watch is _KEEP:
        watch = load_doc(path)["watch"]
    if tries is _KEEP:
        tries = load_doc(path)["tries"]

    cutoff = now - timedelta(days=PRUNE_DAYS)
    kept = {gid: rec for gid, rec in sniped.items()
            if (_parse(rec.get("commence_time")) or now) >= cutoff}
    pruned = len(sniped) - len(kept)
    # By when it was REPORTED: after a long outage the kickoff can already be older
    # than the cutoff, and forgetting the report would let it be reported again.
    kept_missed = {gid: rec for gid, rec in (missed or {}).items()
                   if (_parse(rec.get("reported_at"))
                       or _parse(rec.get("commence_time")) or now) >= cutoff}
    # Never dropped by age: only a snipe or a posted report settles a game. The one
    # exception is a game that moved to a new id, which is followed there instead.
    kept_watch = {gid: rec for gid, rec in
                  unresolved(watch or {}, sniped, missed or {}).items()
                  if not rec.get("moved_to")
                  or (_parse(rec.get("saved_at")) or now) >= cutoff}
    kept_opener = {k: rec for k, rec in (opener or {}).items()
                   if (_parse(rec.get("fire_at")) or now) >= cutoff}
    kept_tries = {k: rec for k, rec in
                  open_tries(tries or {}, sniped, opener or {}).items()
                  if (_parse(rec.get("last_at") or rec.get("asked_at")) or now) >= cutoff}
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({
        "_meta": {
            "updated_at": _iso(now),
            "count": len(kept),
            "pruned_older_than_days": PRUNE_DAYS,
            "notes": ("game_ids whose closing line has already been captured, so "
                      "the */15 gate does not pull for them again. Keyed by The "
                      "Odds API event id. Entries are dropped "
                      f"{PRUNE_DAYS} days after kickoff. Written only after a "
                      "pull succeeds — never before, so a failed pull retries."),
            "opener_note": ("per-ISO-week record of the next-week line opener, "
                            "keyed on the SUNDAY's ISO week (Sunday is the last "
                            "day of an ISO week, so the Monday it fires on is a "
                            "different week). fire_at is the last Sunday kickoff "
                            "in America/New_York plus "
                            f"{OPENER_AFTER_H}h, saved BEFORE those games "
                            "disappear: /events drops a game once it finishes, so "
                            "a gate that recomputed at fire time would never "
                            "fire. triggered_at present = that week is done."),
            "missed_note": ("games whose close was NEVER captured and whose miss "
                            "has already been reported as a GitHub issue comment. "
                            "Tracked so the 6h lookback reports each game once "
                            "instead of once every 15 minutes. These are losses, "
                            "not recoveries."),
            "watch_note": ("kickoffs saved while still ahead, because /events drops "
                           "a game once it finishes. If the schedule is unreadable "
                           "from before kickoff until after the final whistle, this "
                           "is the only record that the close was missed. A game "
                           "leaves when it is sniped or its miss has been posted."),
            "tries_note": ("paid pulls that came back without everything a close or "
                           f"an opener needs, at most {PAID_TRIES} each. Saved so a "
                           "new run cannot start the count again. An entry leaves "
                           "when its game is captured or its opener is done."),
        },
        "sniped": dict(sorted(kept.items(), key=lambda kv: kv[1].get("commence_time") or "")),
        "missed": dict(sorted(kept_missed.items(),
                             key=lambda kv: kv[1].get("commence_time") or "")),
        "opener": dict(sorted(kept_opener.items())),
        "watch": dict(sorted(kept_watch.items(),
                             key=lambda kv: kv[1].get("commence_time") or "")),
        "tries": dict(sorted(kept_tries.items())),
    }, indent=2) + "\n")
    return len(kept), pruned


def live_try(rec, kickoff):
    """This game's tries, or None once it kicks off much later than they were for.

    Only LATER starts the count again. A kickoff that flips between two times would
    otherwise be paid for afresh on every flip."""
    was = _parse((rec or {}).get("commence_time"))
    if not was or kickoff >= was + timedelta(minutes=WATCH_MOVE_MIN):
        return None
    return rec


def resting(rec, now, kickoff=None):
    """True while an incomplete reply rules out another pull: just paid, or paid up.

    The wait after a paid pull holds even when the kickoff has moved."""
    if not rec or not rec.get("paid"):
        return False
    last = _parse(rec.get("last_at"))
    if last and now < last + timedelta(minutes=RETRY_MIN):
        return True
    return rec["paid"] >= PAID_TRIES and bool(kickoff is None or live_try(rec, kickoff))


def decide(events, sniped, now, window_min, grace_min, tries=None):
    """(due, horizon, missed) — what is closing, how far to mark, what we lost."""
    tries = tries or {}
    upcoming = []
    missed = []
    for e in events:
        k = _parse(e.get("commence_time"))
        if not k:
            continue
        mins = (k - now).total_seconds() / 60
        if mins <= 0:
            # already started: never pull, but notice a close we failed to catch
            if e.get("id") not in sniped and mins > -60 * MISS_LOOKBACK_HOURS:
                missed.append((e, mins))
            continue
        upcoming.append((e, mins, k))

    due = [(e, mins, k) for e, mins, k in upcoming
           if mins <= window_min and e.get("id") not in sniped
           and not resting(tries.get(e.get("id")), now, k)]
    if not due:
        return [], None, missed

    # anchor the horizon to the earliest kickoff that opened the gate
    earliest = min(k for _, _, k in due)
    horizon = earliest + timedelta(minutes=grace_min)
    return due, horizon, missed


def _matchup(e):
    return f"{e.get('away_team')} @ {e.get('home_team')}"


def plan_watch(events, sniped, watch, now, reported=None):
    """Save the kickoff of every unsniped game still ahead. Returns (watch, changed).

    One already reported missed is saved again only once it has really moved. A small
    drift is the same kickoff, and must not be reported as a second miss."""
    reported = reported or {}
    watch, changed = dict(watch), False
    for e in events:
        k = _parse(e.get("commence_time"))
        if not k or k <= now or not e.get("id") or e["id"] in sniped:
            continue
        if e["id"] in reported and not moved_on(reported[e["id"]], k, WATCH_MOVE_MIN):
            continue
        rec = watch.get(e["id"]) or {}
        old = _parse(rec.get("commence_time"))
        if old and not rec.get("moved_to") and \
           abs((k - old).total_seconds()) < WATCH_MOVE_MIN * 60:
            continue
        watch[e["id"]] = {"commence_time": e["commence_time"],
                          "away_team": e.get("away_team"),
                          "home_team": e.get("home_team"), "saved_at": _iso(now)}
        changed = True
    return watch, changed


def find_misses(events, started, sniped, reported, watch, now):
    """(missed, moved) — every close we failed to take, however long ago.

    `started` is decide()'s list: games /events still shows as under way. This adds
    the saved games it no longer shows, or shows as having started over 6h ago.

    /events beats the saved time whenever it lists the game, so a flexed kickoff is
    not a miss. A game relisted under a new id within RELIST_DAYS is `moved`
    ({old id: new id}): it is saved, and judged, under the new one.
    """
    listed = {e.get("id"): e for e in events}
    found = {e.get("id"): (e, mins) for e, mins in started}
    moved = {}
    for gid, rec in watch.items():
        if gid in sniped or gid in found or rec.get("moved_to") or (
                gid in reported
                and not moved_on(reported[gid], _parse(rec.get("commence_time")))):
            continue
        e = listed.get(gid)
        k = _parse((e or rec).get("commence_time"))
        if not k or k > now:
            continue
        if e is None:
            new = next((x["id"] for x in events
                        if x.get("id") and _matchup(x) == _matchup(rec)
                        and _parse(x.get("commence_time"))
                        and abs(_parse(x["commence_time"]) - k)
                        <= timedelta(days=RELIST_DAYS)), None)
            if new:
                moved[gid] = new
                continue
            e = {"id": gid, "commence_time": rec["commence_time"],
                 "away_team": rec.get("away_team"), "home_team": rec.get("home_team")}
        found[gid] = (e, (k - now).total_seconds() / 60)
    return list(found.values()), moved


def pollable(events, sniped, now, lookahead_min=POLL_LOOKAHEAD_MIN):
    """Unsniped kickoffs far enough out to be worth waiting for, soonest first.

    The bash loop uses this to decide between sleeping and exiting. The gate
    itself never sleeps: keeping it a pure decision function is what makes the
    timing testable, and it means a hung poll cannot wedge inside Python.
    """
    out = []
    for e in events:
        k = _parse(e.get("commence_time"))
        if not k or e.get("id") in sniped:
            continue
        mins = (k - now).total_seconds() / 60
        if 0 < mins <= lookahead_min:
            out.append((e, mins))
    return sorted(out, key=lambda x: x[1])


def in_horizon(events, horizon, now):
    """Games this pull captured the close for: kicking off, up to the horizon."""
    out = []
    for e in events:
        k = _parse(e.get("commence_time"))
        if k and now < k <= horizon:
            out.append(e)
    return out


DEADMAN_HOURS = 26              # moneyline and spread, pulled daily
DEADMAN_TOTALS_HOURS = 8 * 24   # totals, pulled on Mondays
DEADMAN_WRITER = "pull-lines"


def deadman_check(nfl_path, now, max_hours=DEADMAN_HOURS, writer=DEADMAN_WRITER,
                  doc=None):
    """Has the daily line pull stopped, for any market? Costs nothing.

    Checks `_meta.last_pull` for this writer, NOT `_meta.fetched_at`. The sniper
    writes nfl.json too, so fetched_at only says "something pulled" — it would be
    refreshed by a Sunday snipe while the daily pull had been dead for days. And it
    checks each market on its own, or a totals-only pull would hide a day with no
    moneylines.

    `doc` is the already-parsed file, when it was read from somewhere other than
    `nfl_path`. Returns a message when the alarm should fire, else None.
    """
    if doc is None:
        try:
            doc = json.loads(Path(nfl_path).read_text())
        except FileNotFoundError:
            return f"{nfl_path} does not exist — the line pipeline has never run"
        except ValueError:
            return f"{nfl_path} is not readable JSON — the line pipeline may be broken"

    meta = (doc.get("_meta") or {}) if isinstance(doc, dict) else {}
    last = meta.get("last_pull")
    stamps = by_market(last if isinstance(last, dict) else {}, writer)
    if not stamps:
        # That writer has genuinely never run, or the file predates last_pull.
        # Either way the switch cannot vouch for the pipeline, and silence would be
        # a lie.
        return (f"{nfl_path} has no _meta.last_pull['{writer}'] — cannot confirm "
                f"the daily pull is alive")
    problems = []
    for market in MARKETS:
        limit = DEADMAN_TOTALS_HOURS if market == "totals" else max_hours
        ts = _parse(stamps.get(market))
        if not ts:
            problems.append(f"{market}: no readable pull time "
                            f"({stamps.get(market)!r})")
            continue
        age = (now - ts).total_seconds() / 3600
        if age > limit:
            problems.append(f"{market}: last pulled {age:.1f}h ago "
                            f"({stamps[market]}), over the {limit}h limit")
    if problems:
        return f"{writer} looks dead for {'; '.join(problems)}"
    return None


ALARM_STALE = "alarm:pull-lines-stale"
ALARM_MISSED = "alarm:missed-close"
ALARM_DOORBELL = "alarm:doorbell-stale"
ALARM_PARTIAL = "alarm:partial-close"
ALARM_OPENER = "alarm:opener-incomplete"


def is_game_day(events, now):
    """True when a kickoff is close enough that the doorbell matters.

    Outside that, a quiet doorbell is normal and alarming on it would page for
    every weekday night.
    """
    for e in events:
        k = _parse(e.get("commence_time"))
        if not k:
            continue
        h = (k - now).total_seconds() / 3600
        if -GAMEDAY_BEHIND_H <= h <= GAMEDAY_AHEAD_H:
            return True
    return False


def last_run_created(repo, workflow, token, exclude_run_id=None):
    """When a run of `workflow` was last CREATED, newest first.

    Creation, deliberately — not start and not completion. A long-lived poller
    holds the concurrency group, so the dispatches arriving behind it are created
    and then immediately evicted. Those runs never start and never succeed, but
    they prove the doorbell is ringing. Measuring starts would read a healthy
    doorbell as dead for as long as a poller is alive.
    """
    url = (f"https://api.github.com/repos/{repo}/actions/workflows/"
           f"{workflow}/runs?per_page=30")
    req = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "better-bettor/close-gate",
    })
    with urllib.request.urlopen(req, timeout=30, context=_ssl_context()) as r:
        runs = (json.loads(r.read().decode()) or {}).get("workflow_runs") or []
    return newest_created(runs, exclude_run_id)


def newest_created(runs, exclude_run_id=None):
    """Newest `created_at` across runs of ANY status, excluding this run.

    Status is deliberately ignored. While a poller holds the concurrency group the
    dispatches behind it are created and then evicted, so they sit at `cancelled`
    with no start time — yet their existence is the proof the doorbell is ringing.
    Filtering to successful or even started runs would report a perfectly healthy
    doorbell as dead for the entire life of every poller.
    """
    stamps = [_parse(x.get("created_at")) for x in runs
              if str(x.get("id")) != str(exclude_run_id)]
    return max([s for s in stamps if s], default=None)


def doorbell_check(events, now, repo, workflow, token, exclude_run_id=None,
                   max_gap_min=DOORBELL_MAX_GAP_MIN):
    """Is the external doorbell still ringing? Returns a message, or None."""
    if not is_game_day(events, now):
        return None
    try:
        last = last_run_created(repo, workflow, token,
                                exclude_run_id=exclude_run_id)
    except Exception as e:                      # noqa: BLE001
        return (f"could not read {workflow} run history to check the doorbell "
                f"({type(e).__name__}: {e})")
    if not last:
        return (f"no previous {workflow} run found at all — the doorbell has "
                f"never rung")
    gap = (now - last).total_seconds() / 60
    if gap > max_gap_min:
        return (f"the last {workflow} run was created {gap:.0f} min ago, over "
                f"the {max_gap_min} min limit, on a game day. The external "
                f"cron-job.org doorbell has probably stopped — check it, and "
                f"check whether the fine-grained PAT has expired.")
    return None


def ago(mins):
    mins = abs(mins)
    return f"{mins:.0f} min" if mins < 120 else f"{mins / 60:.0f}h"


def alarm(label, title, body, state="firing", throttle_hours=24, auto_close=True):
    return {"label": label, "title": title, "body": body, "state": state,
            "throttle_hours": throttle_hours, "auto_close": auto_close}


def set_output(key, value):
    """Hand a decision to the workflow. Silent when not running in Actions."""
    path = os.getenv("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a") as f:
        f.write(f"{key}={value}\n")


def minutes_since(path, now):
    """Minutes since a fault began. The first call writes the time to `path`; whoever
    sees the fault end deletes it."""
    p = Path(path)
    try:
        since = _parse(p.read_text())
    except (OSError, ValueError):
        since = None
    if not since:
        since = now
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_iso(now))
    return (now - since).total_seconds() / 60


def note_outage(path, now, err, alarms):
    """/events failed. Page only once it has failed without a break for a while.

    The first failure's time lives in a file that the next good reply deletes, so
    one good reply restarts the clock.
    """
    mins = minutes_since(path, now)
    since = now - timedelta(minutes=mins)
    print(f"[wait] /events failing for {mins:.0f} min; pages at {OUTAGE_PAGE_MIN}",
          file=sys.stderr)
    if mins >= OUTAGE_PAGE_MIN:
        print(f"::error::/events has failed for {mins:.0f} min: {err.what}")
        alarms.append(odds_api.down_alarm(err.what, _iso(since), mins))


def schedule_failed(err, args, now, alarms):
    """No schedule this pass: close the gate, and raise whatever that calls for."""
    set_output("pull", "false")
    if err.kind != odds_api.DOWN and err.kind != odds_api.BAD_REQUEST:
        # Stop polling: a running job never sees a changed secret, so only a new
        # run can recover. The doorbell starts one within 10 minutes.
        print(f"::error::close gate: {err.what}")
        set_output("keep_polling", "false")
        if err.kind == odds_api.CREDITS:
            set_output("alarm", odds_api.ALARM_CREDITS)
            alarms.append(odds_api.credits_alarm(err.what))
            alarms.append(odds_api.clear(odds_api.ALARM_KEY))
        else:
            set_output("alarm", odds_api.ALARM_KEY)
            alarms.append(odds_api.key_alarm(err))
        if err.kind != odds_api.KEY_MISSING:         # they answered
            alarms.append(odds_api.clear(odds_api.ALARM_DOWN))
            if args.outage_file:
                Path(args.outage_file).unlink(missing_ok=True)
        return 0
    print(f"::warning::close gate: {err.what}")
    if args.outage_file:
        note_outage(args.outage_file, now, err, alarms)
        set_output("keep_polling", "true")
    return 0


def record_missed(args, now):
    """Remember misses as reported, once alarm.py says their issue was posted."""
    pending = json.loads(Path(args.record_missed).read_text())
    try:
        routed = json.loads(Path(args.routed).read_text())
    except (OSError, ValueError, TypeError):
        routed = []
    if ALARM_MISSED not in routed:
        print(f"::warning::{len(pending)} missed close(s) could not be posted to an "
              f"issue; trying again next pass")
        return 0
    missed = load_missed(args.state)
    for gid, rec in pending.items():
        missed[gid] = {**rec, "reported_at": _iso(now)}
    save_state(args.state, now=now, missed=missed)
    print(f"[ok] recorded {len(pending)} missed close(s) as reported", file=sys.stderr)
    return 0


def next_slate(events, sunday, now, tz=None):
    """The games an opener after `sunday` is for: the next NFL week with any listed.

    A week runs Tuesday to Monday ET, so tomorrow's Monday night game is not in it. The
    week after is the fallback because the Super Bowl follows an empty one. Nothing in
    either means there is no next week to judge the opener by.
    """
    tz = tz or _et()
    weeks = ([], [])
    for e in events:
        k = _parse(e.get("commence_time"))
        if k and k > now:
            days = (k.astimezone(tz).date() - sunday).days
            if 2 <= days <= 15:
                weeks[days > 8].append(e)
    return weeks[0] or weeks[1]


def opener_sunday(rec):
    last = _parse(rec.get("last_sunday_kickoff"))
    return last.astimezone(_et()).date()


def best_book(slate, games):
    """(book, how many of `slate` it has any line for), over a --reply's games."""
    count = {}
    for e in slate:
        for book in games.get(e["id"]) or {}:
            count[book] = count.get(book, 0) + 1
    return max(sorted(count.items()), key=lambda kv: kv[1], default=("no book", 0))


def opener_verdict(args, at, reply, tries, alarms):
    """Is this opener finished? Returns (done, why it was given up or None)."""
    slate = json.loads(Path(args.captured).read_text())
    if not slate and not args.lost:
        print("[ok] opener check skipped: the schedule lists no later games",
              file=sys.stderr)
        return True, None
    book, n = best_book(slate, reply["games"])
    found = f"{book} has {n} of next week's {len(slate)} listed games"
    if args.lost:
        found = "the last pull failed before its reply could be saved"
    elif 2 * n >= len(slate):
        print(f"[ok] opener check passed: {found}", file=sys.stderr)
        return True, None
    key = opener_key(args.mark_opener)
    old = tries.get(key) or {}
    rec = {**old, "first_at": old.get("first_at") or _iso(at), "last_at": _iso(at),
           "paid": (old.get("paid") or 0) + paid_for(reply)}
    waited = (at - _parse(rec["first_at"])).total_seconds() / 60
    if rec["paid"] < PAID_TRIES and (paid_for(reply) or waited < OPENER_EMPTY_MIN):
        # An empty reply is asked again every minute: saving each would be a commit each.
        if paid_for(reply) or not old.get("first_at"):
            tries[key] = rec
        print(f"::warning::opener incomplete: {found}. Trying again "
              f"({rec['paid']} of {PAID_TRIES} paid pulls used)")
        return False, None
    print(f"::error::opener given up: {found}")
    alarms.append(alarm(
        ALARM_OPENER, "[alarm] next week's opening lines are incomplete",
        f"The {args.mark_opener} opener was given up after {rec['paid']} paid pull(s) "
        f"over {waited:.0f} minutes. It needs one book with lines for at least half of "
        f"next week's games. At the end, {found}.\n\nWhatever did come back is "
        f"in Postgres under `writer='opener'`, and the daily pulls carry on.\n\n"
        f"_An event: close this yourself. Each opener is reported once._",
        throttle_hours=0, auto_close=False))
    alarms[-1].update(once_per=[args.mark_opener], carry=True)
    return True, found


def paid_for(reply):
    """1 if this pull cost credits. A reply listing no games is free."""
    return int(bool(reply["games"] or reply["cost"]))


def load_reply(args):
    """What the pull brought back. With --lost, nothing, though it may have cost: its
    lines may never have reached Postgres, so none of them can settle a close."""
    reply = json.loads(Path(args.reply).read_text())
    return {**reply, "games": {}, "cost": reply["cost"] or 1} if args.lost else reply


def merged_state(args):
    """This checkout's state plus what other runs have pushed (--state-ref)."""
    state = load_doc(args.state)
    return merge_docs(state, load_state_ref(args.state_ref)) if args.state_ref else state


def mark_opener(args, now, alarms):
    state = merged_state(args)
    opener, tries = state["opener"], state["tries"]
    before = dict(tries)
    rec = dict(opener.get(args.mark_opener) or {})
    if args.reply:
        reply = load_reply(args)
        done, gave_up = opener_verdict(args, _parse(reply["at"]) or now, reply, tries,
                                       alarms)
        if not done:
            if tries != before:
                save_state(args.state, now=now, opener=opener, tries=tries)
            return 0
        if gave_up:
            rec["incomplete"] = gave_up
    rec["triggered_at"] = _iso(now)
    opener[args.mark_opener] = rec
    # NOTE: sniped is left alone. An opener records only its own week; marking
    # games sniped here would make the close gate skip them.
    save_state(args.state, now=now, opener=opener, tries=tries)
    print(f"[ok] opener for {args.mark_opener} recorded as pulled "
          f"(fire_at was {rec.get('fire_at')}) -> {args.state}", file=sys.stderr)
    print("[ok] games sniped: unchanged — an opener is not a close", file=sys.stderr)
    return 0


def mark_sniped(args, now, captured, horizon, sniped, extra=None):
    recs = {e["id"]: {"commence_time": e.get("commence_time"), "matchup": _matchup(e),
                      "sniped_at": _iso(now), **(extra or {}).get(e["id"], {})}
            for e in captured}
    sniped = {**sniped, **recs}
    if args.ids_out:
        Path(args.ids_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.ids_out).write_text(json.dumps(recs, indent=2) + "\n")
        print(f"[ok] wrote {len(recs)} id(s) to {args.ids_out} for replay",
              file=sys.stderr)
    kept, pruned = save_state(args.state, sniped, now)
    print(f"[ok] marked {len(recs)} game(s) sniped through {horizon} "
          f"-> {args.state} ({kept} tracked"
          + (f", {pruned} pruned)" if pruned else ")"), file=sys.stderr)
    for r in recs.values():
        print(f"     {r['commence_time']}  {r['matchup']}", file=sys.stderr)
    return 0


def mark_reply(args, now, games, alarms):
    """Judge what one closing pull brought back for each game it was for.

    Captured only with all of CLOSE_BOOK's markets. Otherwise the pull is counted, and
    the gate opens again RETRY_MIN later. When no further pull can happen, a game with
    some of them is recorded as partial and reported; one with none is left alone, so
    the missed-close alarm reports it once it kicks off.
    """
    reply = load_reply(args)
    if not paid_for(reply):
        # Leave the file alone too: this happens every minute, and each write would be
        # another commit.
        print("[ok] an empty, free reply: nothing marked, nothing counted",
              file=sys.stderr)
        return 0
    at = _parse(reply["at"]) or now
    state = merged_state(args)
    tries, full, partial = state["tries"], [], []
    for e in games:
        k = _parse(e["commence_time"])
        old = live_try(tries.get(e["id"]), k) or {}
        # The latest kickoff counted for: see live_try.
        latest = max(e["commence_time"], old.get("commence_time") or "", key=_order)
        if k <= at:
            # Paid for all the same, and its kickoff may yet move back ahead of us.
            tries[e["id"]] = {**old, "commence_time": latest, "matchup": _matchup(e),
                              "paid": (old.get("paid") or 0) + 1, "last_at": _iso(at),
                              "unused": (old.get("unused") or 0) + 1}
            print(f"::warning::{_matchup(e)} kicked off before this pull; not marked "
                  f"as captured")
            continue
        books = reply["games"].get(e["id"]) or {}
        got = set(books.get(CLOSE_BOOK) or ())
        seen = got | set(old.get(CLOSE_BOOK) or ())
        rec = {"commence_time": latest, "matchup": _matchup(e),
               "paid": (old.get("paid") or 0) + 1, "last_at": _iso(at),
               "unused": (old.get("unused") or 0) + args.lost,
               CLOSE_BOOK: sorted(seen),
               "other_books": sorted(set(old.get("other_books") or ())
                                     | (set(books) - {CLOSE_BOOK}))}
        last = (rec["paid"] >= PAID_TRIES
                or k - at < timedelta(minutes=LAST_CALL_MIN))
        lacking = [m for m in MARKETS if m not in seen]
        if set(MARKETS) <= got or (last and not lacking):
            full.append(e)
            continue
        tries[e["id"]] = rec
        # A game that has used all its pulls can still be in a later game's.
        n = (f"paid pull {rec['paid']} of {PAID_TRIES}{', the last' if last else ''}"
             if rec["paid"] <= PAID_TRIES else "a later game's pull, no extra cost")
        print(f"::warning::{_matchup(e)}: "
              + ("the reply was lost" if args.lost else
                 f"{CLOSE_BOOK} has {', '.join(sorted(got)) or 'nothing'}") + f" ({n})")
        if last and seen:
            partial.append((e, lacking, rec))
            print(f"::error::partial close: {_matchup(e)} has no {CLOSE_BOOK} "
                  f"{', '.join(lacking)}")
    save_state(args.state, now=now, tries=tries, **{
        m: state[m] for m in ("sniped", "missed", "opener", "watch")})
    if partial:
        alarms.append(partial_alarm(partial))
    extra = {e["id"]: {"partial": lacking} for e, lacking, _ in partial}
    return mark_sniped(args, now, full + [e for e, *_ in partial], args.horizon,
                       state["sniped"], extra)


def _order(ts):
    return _parse(ts) or datetime.min.replace(tzinfo=timezone.utc)


def partial_alarm(partial):
    lines = "\n".join(
        f"- **{_matchup(e)}** — kicks off {e['commence_time']}, missing "
        f"{', '.join(lacking)} after {rec['paid']} pull(s). {others(rec)} "
        f"game_id `{e['id']}`" for e, lacking, rec in partial)
    rec = alarm(
        ALARM_PARTIAL, "[alarm] closing line only partly captured",
        f"{CLOSE_BOOK.title()} did not post every market for these games before "
        f"kickoff, so part of the close is missing. The rest is saved.\n\n{lines}\n\n"
        f"_An event: close this yourself. Each game is reported once._",
        throttle_hours=0, auto_close=False)
    # Raised once, so it must be carried until posted; and if the push that records it
    # never lands, the next run raises it again, so it must not be repeated either.
    return {**rec, "once_per": [f"`{e['id']}`" for e, *_ in partial], "carry": True}


def others(rec):
    books = rec.get("other_books")
    if books:
        return f"Closes were saved from {len(books)} other book(s): {', '.join(books)}."
    return ("Other books' closes may be in Postgres." if rec.get("unused") else
            "No other book's close was saved either.")


def saved_note(tries, e):
    """For a missed close: what the pulls did bring back, if there were any."""
    rec = live_try(tries.get(e.get("id")), _parse(e.get("commence_time")))
    if not rec:
        return ""
    got, unused = rec.get(CLOSE_BOOK), rec.get("unused") or 0
    note = f". Pulled {rec['paid']} time(s)"
    if unused:
        note += (f", {unused} of them no use (the reply was lost, or the game had "
                 f"started)")
    if got or unused < rec["paid"]:
        note += f": {CLOSE_BOOK} had {'only ' + ', '.join(got) if got else 'no lines'}"
    return f"{note}. {others(rec)}"


def main():
    args = parse_args()
    now = _parse(args.now) or _now()
    alarms = []
    try:
        return run(args, now, alarms)
    except Exception as e:                      # noqa: BLE001
        # Exit non-zero so the caller counts it, but only after the alarms already
        # collected are saved: a crash here must not mute them.
        import traceback
        traceback.print_exc()
        print(f"::error::close gate crashed: {type(e).__name__}")
        return 1
    finally:
        # EVERY exit goes through here. The early ones used to skip it, which muted
        # the stale-pull alarm for as long as the key was dead or /events was down.
        if args.alarms_out:
            Path(args.alarms_out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.alarms_out).write_text(json.dumps(alarms, indent=2) + "\n")
            print(f"[ok] wrote {len(alarms)} alarm record(s) to {args.alarms_out}",
                  file=sys.stderr)


def parse_args():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sport", default="americanfootball_nfl")
    ap.add_argument("--window", type=int, default=45,
                    help="open the gate when a game kicks off within N minutes "
                         "(default: 45)")
    ap.add_argument("--grace", type=int, default=15,
                    help="also mark games kicking off within N minutes of the "
                         "earliest game that opened the gate (default: 15)")
    ap.add_argument("--state", default=DEFAULT_STATE,
                    help=f"sniped-games ledger (default: {DEFAULT_STATE})")
    ap.add_argument("--mark", action="store_true",
                    help="record the snipe. Run ONLY after a pull succeeded.")
    ap.add_argument("--horizon", default=None,
                    help="with --mark: the horizon the gate decided (ISO 8601). "
                         "Passing it through makes marking exactly reproduce the "
                         "decision instead of recomputing against a later clock.")
    ap.add_argument("--mark-opener", default=None, metavar="WEEK",
                    help="record that WEEK's opener pull succeeded. Deliberately "
                         "separate from --mark: an opener must NEVER mark games "
                         "as sniped, or the gate would refuse to pull their "
                         "actual closes and a whole week of closing lines would "
                         "be lost to a feature meant to add data.")
    ap.add_argument("--no-opener", action="store_true",
                    help="skip the opener gate entirely")
    ap.add_argument("--opener-after-hours", type=float, default=OPENER_AFTER_H,
                    help=f"hours after the last Sunday kickoff (default "
                         f"{OPENER_AFTER_H})")
    ap.add_argument("--ids-out", default=None,
                    help="with --mark: also write the captured game_ids here, so "
                         "a replay after a rejected push can re-apply them")
    ap.add_argument("--nfl", default="data/nfl.json",
                    help="file the dead-man's switch inspects (default: data/nfl.json)")
    ap.add_argument("--nfl-origin", action="store_true",
                    help="read --nfl from origin/main instead of this checkout, "
                         "which in a long-lived poller is hours old")
    ap.add_argument("--deadman-hours", type=int, default=DEADMAN_HOURS,
                    help=f"alarm when the daily moneyline/spread pull is older "
                         f"than this "
                         f"(default: {DEADMAN_HOURS})")
    ap.add_argument("--state-ref", default=None,
                    help="also treat games sniped at this git ref as sniped, e.g. "
                         "origin/main:data/sniped.json. Lets a long-lived poller "
                         "see snipes other runs have pushed since it checked out.")
    ap.add_argument("--lookahead", type=int, default=POLL_LOOKAHEAD_MIN,
                    help=f"minutes ahead worth staying alive for "
                         f"(default: {POLL_LOOKAHEAD_MIN} = 5.5h, under the 6h "
                         f"job cap)")
    ap.add_argument("--heartbeat-repo", default=None,
                    help="owner/name — enables the doorbell heartbeat check")
    ap.add_argument("--heartbeat-workflow", default="snipe-closes.yml")
    ap.add_argument("--heartbeat-exclude-run", default=None,
                    help="this run's id, so it does not vouch for itself")
    ap.add_argument("--alarms-out", default=None,
                    help="write alarm records here for scripts/alarm.py to route "
                         "into GitHub issues")
    # The next six are how snipe-closes.yml opts in to behaviour its loop has to
    # cooperate with. A job already running when this file changes keeps its OLD loop
    # but can pick up this script through a replay, so every one must stay optional
    # and leaving it out must behave as it did before.
    ap.add_argument("--outage-file", default=None,
                    help="where to remember when /events started failing. Turns on "
                         "polling through an outage, and the alarm for a long one")
    ap.add_argument("--captured-out", default=None,
                    help="write the games this pull is for, for --captured: the closes, "
                         "or next week's games when the opener is due")
    ap.add_argument("--captured", default=None,
                    help="with --mark: mark exactly these games, without asking "
                         "/events again")
    ap.add_argument("--reply", default=None,
                    help="with --captured and --mark or --mark-opener: what the pull "
                         "brought back (fetch_lines.py --reply-out). Only complete "
                         "closes and openers are then marked; the rest are retried")
    ap.add_argument("--lost", action="store_true",
                    help="with --reply: the pull failed after its request went out. "
                         "Count it as paid, and take nothing from it")
    ap.add_argument("--missed-out", default=None,
                    help="write newly missed closes here instead of recording them "
                         "as reported; --record-missed does that once posted")
    ap.add_argument("--record-missed", default=None, metavar="FILE",
                    help="record the misses in FILE (from --missed-out) as reported, "
                         "if --routed shows the issue was posted")
    ap.add_argument("--routed", default=None,
                    help="with --record-missed: alarm.py's --routed-out file")
    ap.add_argument("--retry-delay", type=float, default=5,
                    help="seconds between tries of a rejected key (default: 5)")
    ap.add_argument("--no-deadman", action="store_true",
                    help="skip the dead-man's switch")
    ap.add_argument("--now", default=None,
                    help="override the clock (ISO 8601) — for tests")
    ap.add_argument("--events-file", default=None,
                    help="read events from a file instead of the API — for tests")
    return ap.parse_args()


def run(args, now, alarms):
    # None of these needs the schedule, so none can be lost to an outage.
    if args.record_missed:
        return record_missed(args, now)
    if args.mark_opener:
        return mark_opener(args, now, alarms)
    if args.mark and args.captured and args.reply:
        return mark_reply(args, now, json.loads(Path(args.captured).read_text()), alarms)
    if args.mark and args.captured:
        # By when the prices were fetched: a retry can carry a pull past kickoff, and
        # an in-play line is not a close. Left unmarked, the game is reported missed.
        try:
            at = _parse(json.loads(Path(args.nfl).read_text())["_meta"]["fetched_at"])
        except (OSError, ValueError, KeyError, TypeError):
            at = None
        games = json.loads(Path(args.captured).read_text())
        ok = [e for e in games if _parse(e["commence_time"]) > (at or now)]
        for e in games:
            if e not in ok:
                print(f"::warning::{_matchup(e)} kicked off before this pull; not "
                      f"marked as captured")
        return mark_sniped(args, now, ok, args.horizon, load_state(args.state))

    # FIRST, before anything that can fail or return early. It reads one file and is
    # independent of /events — so an upstream outage, a missing API key or a closed
    # gate must not silence it. It previously sat after the events fetch, which
    # meant a /events outage muted the alarm for the daily pull as well: two
    # unrelated failures collapsed into one silence.
    if not args.no_deadman:
        doc = unread = None
        if args.nfl_origin:
            try:
                doc = read_origin(args.nfl)
            except OriginError as e:
                # Not an alarm by itself: this runs every minute, and the checkout
                # is at most one job old, so it still answers, just later.
                unread = e
                print(f"::warning::dead-man's switch: origin/main unreadable "
                      f"({e}); judging by this job's checkout")
        stale = deadman_check(args.nfl, now, args.deadman_hours, doc=doc)
        if stale:
            if unread:
                stale += (f" (judged by this job's checkout, which may be hours old: "
                          f"origin/main could not be read, {unread})")
            print(f"::error::dead-man's switch: {stale}")
            print(f"[alarm] {stale}", file=sys.stderr)
            alarms.append(alarm(
                ALARM_STALE,
                "[alarm] pull-lines has stopped pulling",
                f"The dead-man's switch tripped.\n\n> {stale}\n\n"
                f"The checked fields are `_meta.last_pull['pull-lines:<market>']` in "
                f"`data/nfl.json` on `main`. Look at the **pull-lines** workflow: a "
                f"cancelled run, a credit block, or an API failure all look like "
                f"this.\n\n"
                f"This issue closes itself once every market is current. The next "
                f"daily run clears h2h and spreads. Totals are pulled on Mondays; to "
                f"clear them sooner (1 credit): "
                f"`gh workflow run pull-lines.yml -f markets=total`"))
        else:
            # a condition: emit `clear` every run so a fixed pipeline auto-closes
            alarms.append(alarm(
                ALARM_STALE, "[alarm] pull-lines has stopped pulling",
                "The daily line pull is current again.", state="clear"))

    state = load_doc(args.state)
    if args.state_ref:
        remote = load_state_ref(args.state_ref)
        new_to_us = set(state_of(remote)["sniped"]) - set(state["sniped"])
        state = merge_docs(state, remote)
        if new_to_us:
            print(f"[note] {len(new_to_us)} game(s) already sniped by another run "
                  f"(seen via {args.state_ref})", file=sys.stderr)
    sniped, reported = state["sniped"], state["missed"]

    try:
        if args.events_file:
            try:
                events = json.loads(Path(args.events_file).read_text())
            except (OSError, ValueError) as e:
                raise odds_api.from_exception(e) from None
        else:
            events = read_schedule(args.sport, delay=args.retry_delay)
        ahead = sum(1 for r in state["watch"].values() if not r.get("moved_to")
                    and (_parse(r.get("commence_time")) or now) > now)
        if not events and ahead:
            raise ApiError(odds_api.DOWN, f"an empty schedule, though {ahead} saved "
                                          f"game(s) have not kicked off")
    except ApiError as e:
        return schedule_failed(e, args, now, alarms)
    alarms += [odds_api.clear(odds_api.ALARM_KEY), odds_api.clear(odds_api.ALARM_DOWN)]
    if args.outage_file:
        Path(args.outage_file).unlink(missing_ok=True)

    # Doorbell heartbeat: costs no credits, writes nothing, needs no commit.
    if args.heartbeat_repo:
        token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_TOKEN")
        if not token:
            print("[note] no GITHUB_TOKEN; skipping the doorbell heartbeat",
                  file=sys.stderr)
        else:
            dead = doorbell_check(events, now, args.heartbeat_repo,
                                  args.heartbeat_workflow, token,
                                  exclude_run_id=args.heartbeat_exclude_run)
            if dead:
                print(f"::error::doorbell: {dead}")
                alarms.append(alarm(
                    ALARM_DOORBELL, "[alarm] the snipe doorbell has stopped",
                    f"{dead}\n\nWithout the doorbell, snipe-closes falls back to "
                    f"its `*/15` schedule, which this repo only honours about 4% "
                    f"of the time — so closes will be missed.\n\nThis issue "
                    f"closes itself once runs resume."))
            else:
                alarms.append(alarm(
                    ALARM_DOORBELL, "[alarm] the snipe doorbell has stopped",
                    "Runs are being created again.", state="clear"))

    tries = state["tries"]
    due, horizon, started = decide(events, sniped, now, args.window, args.grace, tries)
    waiting = pollable(events, sniped, now, args.lookahead)

    if args.mark:       # the pre---captured way, still used by a loop from before it
        h = _parse(args.horizon) or horizon
        if not h:
            print("[note] --mark with nothing due and no --horizon; nothing recorded",
                  file=sys.stderr)
            return 0
        return mark_sniped(args, now, in_horizon(events, h, now), _iso(h), sniped)

    missed, moved = find_misses(events, started, sniped, reported, state["watch"], now)
    state["watch"], changed = plan_watch(events, sniped, state["watch"], now, reported)
    for old, new in moved.items():
        print(f"[ok] {_matchup(state['watch'][old])} was relisted under a new id "
              f"({old} -> {new}); following that one", file=sys.stderr)
        state["watch"][old] = {**state["watch"][old], "moved_to": new,
                               "saved_at": _iso(now)}
        changed = True

    # Opener: record fire_at for any Sunday still ahead, then see if one is due.
    opener_week = opener_rec = None
    if not args.no_opener:
        state["opener"], replanned = plan_openers(events, now, state["opener"],
                                                  after_h=args.opener_after_hours)
        if replanned:
            changed = True
            for k in sorted(state["opener"]):
                rec = state["opener"][k]
                if not rec.get("triggered_at"):
                    print(f"[ok] opener {k}: last Sunday kickoff "
                          f"{rec['last_sunday_kickoff']}, fires "
                          f"{rec['fire_at']} ({rec['games']} games)",
                          file=sys.stderr)
        opener_week, opener_rec = opener_due(state["opener"], now)

    # Missed closes are EVENTS: each game is reported exactly once, so what has been
    # reported is remembered. No throttle: a genuinely new miss pages immediately.
    # A game postponed after its miss was reported is saved in `watch` under its new
    # kickoff, and missing that one too is news.
    again = {gid for gid in reported if gid in state["watch"]}
    fresh = [(e, mins) for e, mins in missed
             if e.get("id") not in reported or e.get("id") in again]
    names = {e.get("id"): (f"`{e.get('id')}` (postponed to "
                           f"{state['watch'][e['id']]['commence_time']}, missed again)"
                           if e.get("id") in again else f"`{e.get('id')}`")
             for e, _ in fresh}
    for e, mins in sorted(missed, key=lambda x: x[1]):
        seen = "" if e.get("id") in names else " (already reported)"
        print(f"::warning::missed close: {_matchup(e)} "
              f"kicked off {ago(mins)} ago and was never sniped{seen}")

    if fresh:
        lines = "\n".join(
            f"- **{_matchup(e)}** — kicked off "
            f"{e.get('commence_time')} ({ago(mins)} ago), game_id {names[e.get('id')]}"
            f"{saved_note(tries, e)}"
            for e, mins in sorted(fresh, key=lambda x: x[1]))
        alarms.append(alarm(
            ALARM_MISSED,
            "[alarm] closing line missed",
            f"These games started without their closing line being captured. "
            f"A missed close cannot be recovered later.\n\n{lines}\n\n"
            f"Likely causes: the API key, the credits or the schedule call were out "
            f"through the whole 45-minute window (each has its own alarm), "
            f"{CLOSE_BOOK.title()} never posted the game, every push attempt failed, "
            f"or the schedule moved after the last gate run. For a game "
            f"no longer listed, the kickoff shown is the last one we saw.\n\n"
            f"_This issue stays open until you close it — a missed close is an "
            f"event, not a condition, so it never 'recovers'. Each game is "
            f"reported once._",
            throttle_hours=0, auto_close=False))
        alarms[-1]["once_per"] = list(names.values())
        # The latest kickoff we knew of: one that drifted earlier than its saved time
        # must not look postponed.
        pending = {e["id"]: {"commence_time": max(
            (r["commence_time"] for r in (e, state["watch"].get(e["id"]),
                                          tries.get(e["id"])) if r),
            key=_parse), "matchup": _matchup(e)} for e, _ in fresh}
        if args.missed_out:
            Path(args.missed_out).write_text(json.dumps(pending, indent=2) + "\n")
        else:
            for gid, rec in pending.items():
                reported[gid] = {**rec, "reported_at": _iso(now)}
            changed = True
            print(f"[ok] recorded {len(fresh)} newly missed close(s) in {args.state} "
                  f"so they are not reported again", file=sys.stderr)
            set_output("missed_recorded", "true")

    # Closes are time-critical and openers are not, so a close always wins a
    # tie; the opener simply fires on the next 10-minute tick.
    if not due and opener_week:
        key = opener_key(opener_week)
        rec = tries.get(key) or {}
        if resting(rec, now):
            print(f"[skip] the {opener_week} opener was incomplete; trying again "
                  f"{RETRY_MIN} minutes after its last pull", file=sys.stderr)
            opener_week = None
        elif rec.get("asked_by") != args.heartbeat_exclude_run:
            # Every run saves this BEFORE paying, and the loop won't pay until it is on
            # main. An opener has no kickoff to end it, so if pushes are failing and the
            # count can't be kept, every run would pay again.
            tries[key] = {**rec, "asked_at": _iso(now),
                          "asked_by": args.heartbeat_exclude_run}
            changed = True

    if changed:
        save_state(args.state, sniped, now, missed=reported, opener=state["opener"],
                   watch=state["watch"], tries=tries)
        set_output("state_changed", "true")

    if not due and opener_week:
        print(f"[ok] gate OPEN for the {opener_week} OPENER — the last Sunday "
              f"kickoff ({opener_rec['last_sunday_kickoff']}) was over "
              f"{args.opener_after_hours:g}h ago, so next week's lines are up",
              file=sys.stderr)
        if args.captured_out:
            Path(args.captured_out).write_text(json.dumps(
                next_slate(events, opener_sunday(opener_rec), now), indent=2) + "\n")
        set_output("pull", "true")
        set_output("pull_reason", "opener")
        set_output("opener_week", opener_week)
        set_output("keep_polling", "false")
        return 0

    if not due:
        # Say WHY it is closed. "next kickoff in 2821 min, window is 2900 min"
        # reads as a contradiction unless the message names the real reason —
        # that everything inside the window has already been sniped.
        in_window = []
        for e in events:
            k = _parse(e.get("commence_time"))
            if k and 0 < (k - now).total_seconds() / 60 <= args.window:
                in_window.append(e)
        done = [e for e in in_window if e.get("id") in sniped]
        rest = [e for e in in_window if e.get("id") not in sniped]
        if rest:                 # unsniped, inside the window and yet not due
            when = (f"{len(rest)} game(s) had an incomplete reply and are waiting "
                    f"{RETRY_MIN} min for a retry, or have used all {PAID_TRIES} paid "
                    f"pulls ({', '.join(_matchup(e) for e in rest[:4])})")
        elif done:
            names = ", ".join(f"{e.get('away_team')} @ {e.get('home_team')}"
                              for e in done[:4])
            when = (f"all {len(done)} game(s) inside the {args.window}-min window "
                    f"are ALREADY SNIPED ({names})")
        else:
            nxt = min((( _parse(e['commence_time']) - now).total_seconds() / 60
                       for e in events if _parse(e.get("commence_time"))
                       and _parse(e["commence_time"]) > now), default=None)
            when = (f"next kickoff in {nxt:.0f} min" if nxt is not None
                    else "no upcoming games")
        print(f"[skip] gate closed — {when}, window is {args.window} min. "
              f"No API pull, no write, no commit.", file=sys.stderr)
        set_output("pull", "false")
        set_output("pull_reason", "none")
        # Tell the caller whether sleeping is worth it, so a poller waits for a
        # kickoff that is coming and exits when nothing is.
        set_output("keep_polling", "true" if waiting else "false")
        if waiting:
            e, mins = waiting[0]
            print(f"[wait] {len(waiting)} unsniped kickoff(s) within "
                  f"{args.lookahead} min; next is {e.get('away_team')} @ "
                  f"{e.get('home_team')} in {mins:.0f} min", file=sys.stderr)
        return 0

    captured = [e for e in in_horizon(events, horizon, now) if e.get("id") not in sniped]
    if args.captured_out:
        Path(args.captured_out).write_text(json.dumps(captured, indent=2) + "\n")
    print(f"[ok] gate OPEN — {len(due)} game(s) inside the {args.window}-min window; "
          f"this pull covers {len(captured)} through {_iso(horizon)}", file=sys.stderr)
    for e, mins, _ in sorted(due, key=lambda x: x[1]):
        print(f"     T-{mins:4.0f} min  {e.get('away_team')} @ {e.get('home_team')}",
              file=sys.stderr)
    set_output("pull", "true")
    set_output("pull_reason", "close")
    set_output("horizon", _iso(horizon))
    set_output("game_count", str(len(captured)))
    # More games may come later in this poller's lifetime; the loop re-enters.
    still = [w for w in waiting if w[0].get("id") not in
             {e["id"] for e in captured}]
    set_output("keep_polling", "true" if still else "false")
    return 0


if __name__ == "__main__":
    sys.exit(main())
