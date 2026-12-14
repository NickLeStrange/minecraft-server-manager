# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Play time: the hours a server may be played on (for example so parents can limit their
children's playing time). Each server's settings are in its schedule (cfg["schedule"]["playtime"]):

    {"enabled", "mode": "stop" | "kick",
     "slots": [{"id", "days": [0-6, Monday is 0], "from": "16:00", "to": "19:00"}],
     "allowed": [player names never kicked (mode "kick")],
     "warn": [15, 5, 1], "warn_template", "countdown", "countdown_template",
     "backup": back up when the server stops at the end of play time (mode "stop")}

A slot whose end is earlier than its start goes past midnight (20:00 to 01:00); one ending at
00:00 ends at midnight. Slots that touch or overlap count as one stretch of play time.

  * "stop": the server is started when play time begins and stopped (after warnings and a
    countdown, like a restart) when it ends. Outside play time only the desktop app may start
    it; it then runs until the end of the next play time.
  * "kick": the server keeps running, but outside play time players are kicked (after the
    warnings), and anyone joining is kicked straight away, except the players listed in "allowed".

The computer's own clock and time zone are used. What the scheduler remembers between app
starts is in cfg["play_state"]: "opened" (the start of the stretch of play time it last started
the server for, so it's started once, not again after being stopped by hand) and "override"
(when a server started by hand outside play time stops).

Nothing here imports the rest of the app, so it can be tested alone.
"""

import re
import uuid
from datetime import datetime, timedelta

DAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
DAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MODES = {"stop": "Stop the server", "kick": "Kick players"}
MAX_SLOTS = 50
MAX_ALLOWED = 200
NAME_RE = re.compile(r"[A-Za-z0-9 _#.-]{1,32}")
KICK_AGAIN = 10.0       # seconds before the same player is kicked again (if the kick didn't work)


class PlayTimeError(ValueError):
    """Play time settings that can't be saved, with the reason in plain words."""


def default():
    """A server's play time settings to start with: off, no play times yet."""
    return {"enabled": False, "mode": "stop", "slots": [], "allowed": [], "warn": [15, 5, 1],
            "warn_template": "playtime-warning", "countdown": True,
            "countdown_template": "playtime-countdown", "backup": True}


def _time(v, what):
    """"4:00" -> "04:00" (PlayTimeError if it isn't a time)."""
    m = re.fullmatch(r"\s*(\d{1,2})[:.]?(\d{2})?\s*", v) if isinstance(v, str) else None
    if not m or int(m.group(1)) > 24 or int(m.group(2) or 0) > 59 or (int(m.group(1)) == 24 and int(m.group(2) or 0)):
        raise PlayTimeError(f"The {what} time must be a time on the 24-hour clock, like 16:00.")
    h = int(m.group(1)) % 24     # 24:00 is midnight
    return f"{h:02d}:{int(m.group(2) or 0):02d}"


def clean_slot(s):
    """One play time, checked."""
    if not isinstance(s, dict):
        raise PlayTimeError("Each play time must be an object.")
    days = s.get("days")
    if not isinstance(days, list) or not days or not all(isinstance(d, int) and not isinstance(d, bool)
                                                          and 0 <= d <= 6 for d in days):
        raise PlayTimeError("Choose at least one day for each play time.")
    start, end = _time(s.get("from"), "start"), _time(s.get("to"), "end")
    if start == end:
        raise PlayTimeError("A play time must end at a different time than it starts.")
    sid = s.get("id")
    if not isinstance(sid, str) or not re.fullmatch(r"[a-z0-9]{1,40}", sid):
        sid = uuid.uuid4().hex[:10]
    return {"id": sid, "days": sorted(set(days)), "from": start, "to": end}


def clean(v, old=None, template_ids=None):
    """A server's play time settings from the app or the portal, checked. Missing keys keep
    their old values (old: the current settings)."""
    if not isinstance(v, dict):
        raise PlayTimeError("Bad play time settings.")
    out = dict(default())
    out.update(old or {})
    for k in ("enabled", "countdown", "backup"):
        if k in v:
            if not isinstance(v[k], bool):
                raise PlayTimeError(f"“{k}” must be true or false.")
            out[k] = v[k]
    if "mode" in v:
        if v["mode"] not in MODES:
            raise PlayTimeError("The mode must be stop or kick.")
        out["mode"] = v["mode"]
    if "slots" in v:
        if not isinstance(v["slots"], list) or len(v["slots"]) > MAX_SLOTS:
            raise PlayTimeError(f"A server can have up to {MAX_SLOTS} play times.")
        out["slots"] = [clean_slot(s) for s in v["slots"]]
    if "allowed" in v:
        names = v["allowed"]
        if not isinstance(names, list) or len(names) > MAX_ALLOWED:
            raise PlayTimeError(f"Up to {MAX_ALLOWED} players can always be allowed.")
        out["allowed"] = []
        for n in names:
            if not isinstance(n, str) or not NAME_RE.fullmatch(n.strip()):
                raise PlayTimeError(f"“{n}” isn't a player name.")
            if n.strip().lower() not in {x.lower() for x in out["allowed"]}:
                out["allowed"].append(n.strip())
    if "warn" in v:
        w = v["warn"]
        if not isinstance(w, list) or not all(isinstance(x, int) and not isinstance(x, bool) and 0 < x <= 1440
                                              for x in w):
            raise PlayTimeError("Warnings must be minutes from 1 to 1440.")
        out["warn"] = sorted(set(w), reverse=True)
    for k in ("warn_template", "countdown_template"):
        if k in v:
            out[k] = v[k] if template_ids is None or v[k] in template_ids else None
    if out["enabled"] and not out["slots"]:
        raise PlayTimeError("Add at least one play time before turning play time on.")
    return out


# --------------------------------------------------------------------------
# Working out when play time is
# --------------------------------------------------------------------------

def _at(day, hhmm):
    """The epoch time of a clock time on a date (local time)."""
    h, m = map(int, hhmm.split(":"))
    return datetime(day.year, day.month, day.day, h, m).timestamp()


def stretches(slots, now, days_back=1, days_ahead=8):
    """The play times around `now` as (start, end) epoch times, sorted, with touching and
    overlapping ones joined into one."""
    today = datetime.fromtimestamp(now).date()
    spans = []
    for offset in range(-days_back, days_ahead + 1):
        d = today + timedelta(days=offset)
        for s in slots:
            if d.weekday() not in s["days"]:
                continue
            start = _at(d, s["from"])
            end_day = d if s["to"] > s["from"] else d + timedelta(days=1)
            spans.append((start, _at(end_day, s["to"])))
    spans.sort()
    out = []
    for a, b in spans:
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def state(p, now):
    """Where `now` is in the play times: (open, start, end) for the stretch of play time it's
    in, or (False, next start, its end) when it isn't (None, None if there's none in a week)."""
    for a, b in stretches(p.get("slots") or [], now):
        if a <= now < b:
            return True, a, b
        if a > now:
            return False, a, b
    return False, None, None


def next_end(p, now):
    """The end of the play time going on now, or else of the next one (None if there's none)."""
    _open, _a, b = state(p, now)
    return b


def say_when(ts, now):
    """A time as words, from `now`: "at 19:00", "tomorrow at 16:00", "on Monday at 16:00"."""
    if ts is None:
        return "not this week"
    t = datetime.fromtimestamp(ts)
    days = (t.date() - datetime.fromtimestamp(now).date()).days
    clock = t.strftime("%H:%M")
    if days <= 0:
        return f"at {clock}"
    if days == 1:
        return f"tomorrow at {clock}"
    if days < 7:
        return f"on {DAY_NAMES[t.weekday()]} at {clock}"
    return f"on {t.strftime('%d %B')} at {clock}"


def describe_slot(s):
    """One play time as words: "Mon–Fri 16:00–19:00", "Every day 09:00–20:00"."""
    days = s["days"]
    if days == list(range(7)):
        when = "Every day"
    elif days == [0, 1, 2, 3, 4]:
        when = "Mon–Fri"
    elif days == [5, 6]:
        when = "Sat–Sun"
    elif len(days) > 2 and days == list(range(days[0], days[-1] + 1)):
        when = f"{DAYS[days[0]]}–{DAYS[days[-1]]}"
    else:
        when = ", ".join(DAYS[d] for d in days)
    to = "midnight" if s["to"] == "00:00" else s["to"]
    return f"{when} {s['from']}–{to}" + (" (next day)" if "00:00" < s["to"] < s["from"] else "")


def status_text(p, now):
    """The state of play time as a sentence, for the app and the portal."""
    if not p.get("enabled"):
        return "Play time is off: the server can be played on at any time."
    is_open, start, end = state(p, now)
    if is_open:
        until = say_when(end, now)
        return f"Play time now, until {until[3:] if until.startswith('at ') else until}."
    if start is None:
        return "No play time in the coming week."
    return f"Outside play time. Play time starts {say_when(start, now)}."


def kick_reason(p, now):
    """What a kicked player is told."""
    _open, start, _end = state(p, now)
    if start is None:
        return "Play time is over."
    return f"Play time is over. You can play again {say_when(start, now)}."


def allowed(p, player):
    """True if this player may stay outside play time (mode "kick")."""
    return player.lower() in {n.lower() for n in p.get("allowed") or []}


def kick_command(edition, player, reason):
    """The console command that kicks a player with a reason (None if the name can't be used)."""
    reason = " ".join(reason.split())
    if edition == "java":
        if not re.fullmatch(r"[A-Za-z0-9_.]{1,17}", player):
            return None
        return f"kick {player} {reason}"
    return 'kick "' + player.replace('"', "") + '" ' + reason
