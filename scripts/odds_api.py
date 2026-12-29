"""
odds_api.py — what a failed Odds API call means, and the alarm it raises.

Shared by close_gate.py (/events) and fetch_lines.py (/odds) so a dead key reads
the same whichever hits it first. Standard library only: the gate runs without
`pip install`.

NOTHING FROM THE API OR THE HTTP LIBRARY GOES INTO AN ALARM. Issues are public and
Actions masks secrets in logs only; a `requests` error quotes the whole URL,
`apiKey=` included. ApiError.what is always one of our own fixed phrases.
"""

import json

ALARM_KEY = "alarm:odds-api-key"
ALARM_CREDITS = "alarm:odds-credits"
ALARM_DOWN = "alarm:events-down"
ALARM_EMPTY = "alarm:odds-empty"

# ApiError.kind
KEY_MISSING = "key_missing"
KEY_INVALID = "key_invalid"
KEY_DEACTIVATED = "key_deactivated"
KEY_REJECTED = "key_rejected"          # a 401/403 with no code we recognise
CREDITS = "credits"
DOWN = "down"                          # outage, rate limit, unreadable reply
BAD_REQUEST = "bad_request"            # any other 4xx: ours to fix, not a blip
MAYBE_CHARGED = "maybe_charged"        # sent, no reply: don't pay again on a hunch

KEY_KINDS = {KEY_MISSING, KEY_INVALID, KEY_DEACTIVATED, KEY_REJECTED}

# https://the-odds-api.com/liveapi/guides/v4/api-error-codes.html
CODES = {
    "MISSING_KEY": (KEY_MISSING, "the request carried no API key"),
    "INVALID_KEY": (KEY_INVALID, "the API says this key is not valid"),
    "DEACTIVATED_KEY": (KEY_DEACTIVATED, "the API says this key is deactivated"),
    "OUT_OF_USAGE_CREDITS": (CREDITS, "the API says this month's credits are used up"),
}


class ApiError(RuntimeError):
    """An Odds API call failed. `what` is safe to publish."""

    def __init__(self, kind, what):
        super().__init__(what)
        self.kind = kind
        self.what = what


def missing_key():
    return ApiError(KEY_MISSING, "ODDS_API_KEY is empty or not set")


def from_response(status, body):
    """The ApiError for a non-2xx reply. `body` is bytes or text, never quoted."""
    try:
        code = json.loads(body).get("error_code")
    except (ValueError, TypeError, AttributeError):
        code = None
    if code in CODES:
        return ApiError(*CODES[code])
    if status in (401, 403):
        return ApiError(KEY_REJECTED, f"the API rejected this key (HTTP {status})")
    if status == 429:
        return ApiError(DOWN, "rate limited (HTTP 429)")
    if status >= 500:
        return ApiError(DOWN, f"HTTP {status}")
    return ApiError(BAD_REQUEST, f"HTTP {status}")


def from_exception(e, kind=DOWN):
    """The ApiError for a call that got no usable reply. Only the type is kept."""
    return ApiError(kind, f"no usable reply ({type(e).__name__})")


def record(label, title, body, state="firing"):
    return {"label": label, "title": title, "body": body, "state": state,
            "throttle_hours": 24, "auto_close": True}


KEY_TITLE = "[alarm] the Odds API key is missing or rejected"
CREDITS_TITLE = "[alarm] out of Odds API credits"
DOWN_TITLE = "[alarm] the Odds API schedule is unreachable"
EMPTY_TITLE = "[alarm] the Odds API is returning no odds"


def key_alarm(err):
    fix = {
        KEY_MISSING: "Add the key as the `ODDS_API_KEY` repo secret.",
        KEY_DEACTIVATED: "The subscription behind it has probably lapsed. Get a "
                         "working key at https://the-odds-api.com and put it in the "
                         "`ODDS_API_KEY` repo secret.",
    }.get(err.kind, "Get the current key from https://the-odds-api.com and put it in "
                    "the `ODDS_API_KEY` repo secret.")
    return record(ALARM_KEY, KEY_TITLE,
                  f"No lines or closes can be captured: {err.what}.\n\n"
                  f"**Fix:** {fix} (Settings → Secrets and variables → Actions)\n\n"
                  f"Runs that start after the change pick it up. This issue closes "
                  f"itself on the first call the API accepts.")


def credits_alarm(what):
    return record(ALARM_CREDITS, CREDITS_TITLE,
                  f"A pull was refused: {what}\n\n"
                  f"Until credits are back, daily pulls and closing lines are being "
                  f"missed. They reset on the 1st. **Fix:** wait for the reset, or move "
                  f"to a bigger plan (and raise `MONTHLY_CAP` in `fetch_lines.py`).\n\n"
                  f"This issue closes itself on the next pull that succeeds. The free "
                  f"schedule call working does not count.")


def down_alarm(what, since, minutes):
    return record(ALARM_DOWN, DOWN_TITLE,
                  f"The free `/events` call has failed for {minutes:.0f} minutes "
                  f"without a break (since {since}). Last error: {what}.\n\n"
                  f"The sniper cannot see kickoffs until it answers, so closes in that "
                  f"time will be missed. It retries every minute. There is nothing to "
                  f"fix here unless the API's site says otherwise: "
                  f"https://the-odds-api.com\n\nThis issue closes itself on the first "
                  f"good reply.")


def empty_alarm(expected, tried):
    return record(ALARM_EMPTY, EMPTY_TITLE,
                  f"`/odds` answers normally but lists no games, though {expected} "
                  f"({tried}).\n\n"
                  f"Nothing was overwritten: `data/nfl.json` still holds the last good "
                  f"lines. The sniper asks again every minute until kickoff, and "
                  f"pull-lines at its next run. An empty reply is free. If this lasts "
                  f"past a kickoff, that close is reported as missed.\n\n"
                  f"There is nothing to fix here unless the API's site says otherwise: "
                  f"https://the-odds-api.com\n\nThis issue closes itself on the next "
                  f"pull that returns games.")


def clear(label):
    title = {ALARM_KEY: KEY_TITLE, ALARM_CREDITS: CREDITS_TITLE,
             ALARM_DOWN: DOWN_TITLE, ALARM_EMPTY: EMPTY_TITLE}[label]
    body = {ALARM_KEY: "The API accepted the key.",
            ALARM_CREDITS: "A pull succeeded, so there are credits again.",
            ALARM_DOWN: "The API is answering again.",
            ALARM_EMPTY: "A pull returned games again."}[label]
    return record(label, title, body, state="clear")
