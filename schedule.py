"""Scheduled messages, scheduled restarts and backups.

Message templates are shared by all servers (AppConfig.data["templates"]). Each server's own
plan lives in its config under "schedule":

    {"messages": [{"id", "template", "every", "unit", "enabled", "only_players", "last"}],
     "restart":  {"enabled", "mode": "interval"|"daily", "every", "unit", "times": ["04:00"],
                  "warn": [30, 10, 5, 1], "warn_template", "countdown", "countdown_template",
                  "do_restart"},
     "backup":   {"world", "config"}}

and its backup folder and how many automatic backups to keep are "backup_dir" and "backup_keep".
"""

import fnmatch
import io
import gzip
import json
import math
import os
import re
import shutil
import tarfile
import time
import uuid
import zlib
from datetime import datetime, timedelta

import core
from core import State

# --------------------------------------------------------------------------
# Chat formatting
# --------------------------------------------------------------------------

# name, § code, colour, friendly name
# Minecraft's 16 chat colours.
COLORS = [
    ("black", "0", "#000000", "Black"), ("dark_blue", "1", "#0000AA", "Dark blue"),
    ("dark_green", "2", "#00AA00", "Dark green"), ("dark_aqua", "3", "#00AAAA", "Dark aqua"),
    ("dark_red", "4", "#AA0000", "Dark red"), ("dark_purple", "5", "#AA00AA", "Purple"),
    ("gold", "6", "#FFAA00", "Gold"), ("gray", "7", "#AAAAAA", "Gray"),
    ("dark_gray", "8", "#555555", "Dark gray"), ("blue", "9", "#5555FF", "Blue"),
    ("green", "a", "#55FF55", "Green"), ("aqua", "b", "#55FFFF", "Aqua"),
    ("red", "c", "#FF5555", "Red"), ("light_purple", "d", "#FF55FF", "Pink"),
    ("yellow", "e", "#FFFF55", "Yellow"), ("white", "f", "#FFFFFF", "White"),
]
COLOR = {c[0]: c for c in COLORS}
# Text styles, named as in Java's text components.
STYLES = ["bold", "italic", "underlined", "strikethrough", "obfuscated"]
BEDROCK_STYLE = {"bold": "l", "italic": "o", "obfuscated": "k"}   # Bedrock has no underline/strikethrough
SHOW = [("chat", "Chat message"), ("title", "Big title on screen"), ("actionbar", "Above the hotbar")]

PLACEHOLDERS = [
    ("{server}", "Server name"), ("{player}", "The player who joined (join messages)"),
    ("{players}", "Players online"), ("{time}", "Time left before a restart"),
    ("{minutes}", "Minutes left"), ("{seconds}", "Seconds left"), ("{clock}", "Clock time (e.g. 18:30)"),
]

EMOJI = re.compile("[\U00010000-\U0010FFFF☀-➿️‍]")


def clean_text(s):
    """Minecraft can't show emoji: drop them."""
    return EMOJI.sub("", s)


def fill(runs, values):
    """Put values into the placeholders of every run."""
    out = []
    for r in runs:
        t = r.get("text", "")
        for k, v in values.items():
            t = t.replace("{" + k + "}", str(v))
        if t:
            out.append(dict(r, text=clean_text(t)))
    return out


def plain(runs):
    """The text of a message without any formatting."""
    return "".join(r.get("text", "") for r in runs)


def java_component(runs):
    """A text component for tellraw/title. JSON that is also valid SNBT (Java 1.21.5+)."""
    extra = []
    for r in runs:
        part = {"text": r["text"]}
        if r.get("color") in COLOR:
            part["color"] = r["color"]
        for s in STYLES:
            if r.get(s):
                part[s] = True
        extra.append(part)
    return json.dumps({"text": "", "extra": extra}, ensure_ascii=False)


def bedrock_text(runs):
    """A message as Bedrock text: each part starts with §r (reset), then its colour code and §l
    (bold), §o (italic), §k (scrambled). Bedrock has no underline or strikethrough codes.
    """
    out = []
    for r in runs:
        codes = "§r"
        if r.get("color") in COLOR:
            codes += "§" + COLOR[r["color"]][1]
        for s, code in BEDROCK_STYLE.items():
            if r.get(s):
                codes += "§" + code
        out.append(codes + r["text"])
    return "".join(out)


def target_for(edition, player):
    """How to name one player in a command."""
    if edition == "java":
        return player if re.fullmatch(r"[A-Za-z0-9_.]{1,17}", player) else None
    # Bedrock gamertags can have spaces: quote them
    return '"' + player.replace('"', "") + '"'


def command_for(edition, show, runs, target="@a"):
    """The server command that shows these runs to `target` (everyone by default)."""
    if edition == "java":
        comp = java_component(runs)
        return f"tellraw {target} {comp}" if show == "chat" else f"title {target} {show} {comp}"
    raw = json.dumps({"rawtext": [{"text": bedrock_text(runs)}]}, ensure_ascii=False)
    return f"tellraw {target} {raw}" if show == "chat" else f"titleraw {target} {show} {raw}"


def markup(runs, limit=None):
    """Pango markup, for showing a template in the app."""
    from gi.repository import GLib
    out, n = [], 0
    for r in runs:
        t = r.get("text", "")
        if limit is not None:
            t = t[:max(limit - n, 0)]
            n += len(t)
        t = GLib.markup_escape_text(t.replace("\n", " ⏎ "))
        if r.get("bold"):
            t = f"<b>{t}</b>"
        if r.get("italic"):
            t = f"<i>{t}</i>"
        if r.get("underlined"):
            t = f"<u>{t}</u>"
        if r.get("strikethrough"):
            t = f"<s>{t}</s>"
        if r.get("color") in COLOR:
            t = f'<span foreground="{COLOR[r["color"]][2]}">{t}</span>'
        out.append(t)
    return "".join(out)


def default_templates():
    """The templates a new installation starts with. Their ids are used as defaults elsewhere."""
    return [
        {"id": "restart-warning", "name": "Restart warning", "show": "chat", "runs": [
            {"text": "[Server] ", "color": "gold", "bold": True},
            {"text": "Restarting in ", "color": "yellow"},
            {"text": "{time}", "color": "red", "bold": True},
            {"text": ". Please find a safe spot!", "color": "yellow"}]},
        {"id": "restart-countdown", "name": "Restart countdown", "show": "chat", "runs": [
            {"text": "Restarting in ", "color": "red"},
            {"text": "{seconds}", "color": "red", "bold": True},
            {"text": "…", "color": "red"}]},
        {"id": "welcome-player", "name": "Welcome player", "show": "chat", "runs": [
            {"text": "Welcome to ", "color": "gold"},
            {"text": "{server}", "color": "yellow", "bold": True},
            {"text": ", {player}! ", "color": "gold"},
            {"text": "Be kind, build cool things, and have fun.", "color": "white"}]},
                {"id": "welcome", "name": "Thanks for playing", "show": "chat", "runs": [
            {"text": "Thanks for playing on ", "color": "aqua"},
            {"text": "{server}", "color": "green", "bold": True},
            {"text": "! Have fun and be kind.", "color": "aqua"}]},
    ]


def new_id():
    """A short random id for a new template or schedule entry."""
    return uuid.uuid4().hex[:10]


# --------------------------------------------------------------------------
# Time
# --------------------------------------------------------------------------

# Units for "every N …" settings, with their length in seconds.
UNITS = [("minutes", 60), ("hours", 3600), ("days", 86400)]
UNIT_SECONDS = dict(UNITS)


def every_seconds(item):
    """The length in seconds of an item's "every N units" setting."""
    return max(1, int(item.get("every", 1))) * UNIT_SECONDS.get(item.get("unit", "minutes"), 60)


def plural(n, word):
    """"1 minute", "5 minutes"."""
    return f"{n} {word}" + ("" if n == 1 else "s")


def say_time(sec):
    """'5 minutes', '1 hour 30 minutes', '45 seconds' (for {time})."""
    sec = max(0, int(round(sec)))
    if sec < 60:
        return plural(sec, "second")
    minutes = math.ceil(sec / 60) if sec % 60 > 5 else sec // 60
    h, m = divmod(minutes, 60)
    if h and m:
        return f"{plural(h, 'hour')} {plural(m, 'minute')}"
    return plural(h, "hour") if h else plural(m, "minute")


def describe_every(item):
    """"Every minute", "Every 30 minutes", "Every 2 days"."""
    n = max(1, int(item.get("every", 1)))
    unit = item.get("unit", "minutes")
    return "Every " + (unit[:-1] if n == 1 else f"{n} {unit}")


def parse_times(text):
    """'4:00, 16:30' -> ['04:00', '16:30'] (raises ValueError on a bad time)."""
    out = []
    for part in re.split(r"[,\s]+", text.strip()):
        if not part:
            continue
        m = re.fullmatch(r"(\d{1,2})[:.]?(\d{2})?", part)
        if not m or int(m.group(1)) > 23 or int(m.group(2) or 0) > 59:
            raise ValueError(part)
        out.append(f"{int(m.group(1)):02d}:{int(m.group(2) or 0):02d}")
    return sorted(set(out))


def parse_minutes(text):
    """'30, 10, 5, 1' -> [30, 10, 5, 1]."""
    out = set()
    for part in re.split(r"[,\s]+", text.strip()):
        if part:
            v = int(part)
            if v <= 0 or v > 24 * 60:
                raise ValueError(part)
            out.add(v)
    return sorted(out, reverse=True)


def next_daily(times, after):
    """The first of the daily clock times strictly after `after` (epoch seconds)."""
    base = datetime.fromtimestamp(after)
    best = None
    for day in range(0, 3):
        d = base.date() + timedelta(days=day)
        for t in times:
            h, m = map(int, t.split(":"))
            ts = datetime(d.year, d.month, d.day, h, m).timestamp()
            if ts > after and (best is None or ts < best):
                best = ts
        if best:
            return best
    return None


def default_restart():
    """The restart settings a server starts with (off, daily at 04:00, warnings 15, 5 and 1 minutes
    before).
    """
    return {"enabled": False, "mode": "daily", "every": 12, "unit": "hours", "times": ["04:00"],
            "warn": [15, 5, 1], "warn_template": "restart-warning", "countdown": True,
            "countdown_template": "restart-countdown", "do_restart": True}


def plan(cfg):
    """The server's schedule settings, with defaults filled in."""
    s = cfg.setdefault("schedule", {})
    s.setdefault("messages", [])
    s.setdefault("join", [])
    r = s.setdefault("restart", {})
    for k, v in default_restart().items():
        r.setdefault(k, v)
    b = s.setdefault("backup", {})
    b.setdefault("world", True)
    b.setdefault("config", True)
    return s


# --------------------------------------------------------------------------
# Backups
# --------------------------------------------------------------------------

# The files and folders that make up a server's settings, per edition (backed up with "settings").
CONFIG_FILES = {
    "java": ["server.properties", "ops.json", "whitelist.json", "banned-players.json", "banned-ips.json",
             "eula.txt"],
    "bedrock": ["server.properties", "allowlist.json", "permissions.json", "packetlimitconfig.json", "config"],
}
SETTINGS_NAME = "mc-server-manager-settings.json"


def backup_dir(cfg):
    """Where this server's backups go: the folder the user chose, or <server>/backups."""
    return cfg.get("backup_dir") or os.path.join(cfg["dir"], "backups")


def _safe(name):
    """A server name made safe for use in a file name."""
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_") or "server"


def _walk(path, root):
    """(full path, name in the archive, size) of every file under path."""
    if os.path.isfile(path):
        yield path, os.path.relpath(path, root), os.path.getsize(path)
        return
    for d, _dirs, files in os.walk(path):
        for f in files:
            p = os.path.join(d, f)
            if os.path.isfile(p) and not os.path.islink(p):
                yield p, os.path.relpath(p, root), os.path.getsize(p)


def make_backup(ctrl, world=True, config=True, auto=True, progress=None):
    """Archive the world and/or the settings into the backup folder, check the archive, and
    (for automatic backups) remove the oldest ones beyond the number to keep.
    Returns a short summary. Raises RuntimeError when something goes wrong."""
    cfg = ctrl.cfg
    root = ctrl.directory
    files = []
    if world:
        wd = ctrl.world_dir()
        if not os.path.isdir(wd):
            raise RuntimeError(f"World folder not found: {wd}")
        files += list(_walk(wd, root))
    if config:
        for name in CONFIG_FILES[cfg["type"]]:
            p = os.path.join(root, name)
            if os.path.exists(p):
                files += list(_walk(p, root))
    if not files and not config:
        raise RuntimeError("Nothing to back up.")
    total = sum(f[2] for f in files)

    dest_dir = backup_dir(cfg)
    os.makedirs(dest_dir, exist_ok=True)
    free = shutil.disk_usage(dest_dir).free
    if free < total * 0.6 + 50 * 1048576:
        raise RuntimeError(f"Not enough free disk space in {dest_dir}: {core.fmt_bytes(free)} free, "
                           f"the backup needs up to {core.fmt_bytes(total)}.")
    what = "+".join(w for w, on in (("world", world), ("settings", config)) if on)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    dest = os.path.join(dest_dir, f"{_safe(cfg['name'])}-{'auto' if auto else 'manual'}-{what}-{stamp}.tar.gz")
    part = dest + ".part"
    expected = {}
    settings = json.dumps(cfg, indent=2).encode() if config else None
    try:
        done = 0
        with tarfile.open(part, "w:gz", compresslevel=6) as tar:
            for path, arc, size in files:
                tar.add(path, arcname=arc, recursive=False)
                expected[arc] = os.path.getsize(path) if os.path.exists(path) else size
                done += size
                if progress:
                    progress(done, total)
            if settings is not None:
                info = tarfile.TarInfo(SETTINGS_NAME)
                info.size = len(settings)
                info.mtime = time.time()
                tar.addfile(info, io.BytesIO(settings))
                expected[SETTINGS_NAME] = len(settings)
        # Check the archive before giving it its real name: a damaged backup never looks like a good
        # one.
        verify_backup(part, expected)
        os.replace(part, dest)
    except BaseException:
        try:
            os.remove(part)
        except OSError:
            pass
        raise
    removed = prune_backups(cfg) if auto else 0
    msg = (f"Saved and checked {os.path.basename(dest)} ({len(expected)} files, "
           f"{core.fmt_bytes(os.path.getsize(dest))}) in {dest_dir}.")
    if removed:
        msg += f" Removed {plural(removed, 'older automatic backup')}."
    return msg


def verify_backup(path, expected):
    """Read the whole archive back: every file must be there, the right size, and readable
    (gzip checks its checksum as it's read)."""
    seen = {}
    try:
        with gzip.open(path, "rb") as gz, tarfile.open(fileobj=gz, mode="r|") as tar:
            for m in tar:
                if not m.isfile():
                    continue
                f = tar.extractfile(m)
                n = 0
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    n += len(chunk)
                if n != m.size:
                    raise RuntimeError(f"{m.name} is damaged in the archive")
                seen[m.name] = m.size
            # read to the very end, so gzip checks the archive's checksum
            while gz.read(1 << 20):
                pass
    except (tarfile.TarError, OSError, EOFError, zlib.error) as e:
        raise RuntimeError(f"The backup archive could not be read back: {e}")
    missing = [n for n in expected if n not in seen]
    wrong = [n for n in expected if n in seen and seen[n] != expected[n]]
    if missing or wrong:
        raise RuntimeError(f"The backup didn't check out: {len(missing)} missing and "
                           f"{len(wrong)} wrong-sized files (e.g. {(missing + wrong)[0]})")
    return len(seen)


def prune_backups(cfg):
    """Delete this server's oldest automatic backups beyond the number to keep.

    Only files named "<server>-auto-…tar.gz" are ever deleted, so manual backups and anything
    else in the folder are safe. Returns how many were removed.
    """
    keep = int(cfg.get("backup_keep", 10))
    if keep <= 0:
        return 0
    d = backup_dir(cfg)
    pattern = f"{_safe(cfg['name'])}-auto-*.tar.gz"
    try:
        mine = [os.path.join(d, f) for f in os.listdir(d) if fnmatch.fnmatch(f, pattern)]
    except OSError:
        return 0
    mine.sort(key=os.path.getmtime, reverse=True)
    removed = 0
    for old in mine[keep:]:
        try:
            os.remove(old)
            removed += 1
        except OSError:
            pass
    return removed


# --------------------------------------------------------------------------
# The scheduler
# --------------------------------------------------------------------------

class _ServerState:
    """What the scheduler remembers about one server's coming restart (not saved to disk)."""
    def __init__(self):
        """Nothing planned yet."""
        self.target = None        # epoch time of the coming restart
        self.key = None           # settings the target was worked out from
        self.manual = False       # started with "Restart with countdown"
        self.warned = set()
        self.counted = set()
        self.last_fire = 0.0


class Scheduler:
    """Called a few times a second. Sends due messages and runs restart countdowns.

    templates() returns the shared template list; save() stores the config;
    restart(ctrl) is called when a restart's time is up."""

    def __init__(self, templates, save, restart, notify=None):
        """See the class text for the three callbacks. notify is optional and currently unused."""
        self.templates, self.save, self.restart_cb = templates, save, restart
        self.notify = notify or (lambda ctrl, text: None)
        self.state = {}

    def _st(self, ctrl):
        """The restart memory for a server (made on first use)."""
        return self.state.setdefault(ctrl.cfg["id"], _ServerState())

    def template(self, tid):
        """The template with this id, or None if it was deleted."""
        for t in self.templates():
            if t["id"] == tid:
                return t
        return None

    # ---- sending -----------------------------------------------------------
    def values(self, ctrl, left=None, player=None):
        """The values for the placeholders in a message.

        left: seconds until a restart (for {time}, {minutes}, {seconds}). player: the player who
        joined (for {player}); otherwise the first online player, or "Steve" for tests.
        """
        v = {"server": ctrl.cfg.get("name", ""), "players": len(ctrl.players),
             "clock": datetime.now().strftime("%H:%M"),
             "player": player or (ctrl.players[0] if ctrl.players else "Steve")}
        if left is not None:
            v.update(time=say_time(left), minutes=max(0, math.ceil(left / 60)), seconds=max(0, round(left)))
        return v

    def send(self, ctrl, template, left=None, quiet=False, force=False, player=None, to_player=False):
        """Show a template to everyone on the server. Returns False if it couldn't be sent.
        With nobody online there's no one to show it to (and the server would only answer
        "No player was found"), so it is just noted in the console, unless force is set."""
        if not template or ctrl.proc is None:
            return False
        runs = fill(template.get("runs", []), self.values(ctrl, left, player))
        if not runs:
            return False
        target = "@a"
        if to_player and player:
            target = target_for(ctrl.cfg["type"], player)
            if not target:
                return False
        if not ctrl.players and not force:
            if not quiet:
                ctrl.log(f"[Schedule] “{template.get('name', '')}” not sent, nobody is online: {plain(runs)}", "sys")
            return False
        cmd = command_for(ctrl.cfg["type"], template.get("show", "chat"), runs, target)
        if not ctrl.send(cmd, echo=False):
            return False
        if not quiet:
            who = f" to {player}" if target != "@a" else ""
            ctrl.log(f"[Schedule] Sent “{template.get('name', '')}”{who}: {plain(runs)}", "sys")
        return True

    # ---- restart countdown ----------------------------------------------------
    def _restart_key(self, ctrl, r):
        """A fingerprint of the settings that decide the restart time. When it changes, the time is
        worked out again.
        """
        return json.dumps([r.get(k) for k in ("enabled", "mode", "every", "unit", "times")] + [ctrl.started_at])

    def next_restart(self, ctrl, now=None):
        """When the next restart would be, or None."""
        now = time.time() if now is None else now
        st = self._st(ctrl)
        if st.target and st.manual:
            return st.target
        r = plan(ctrl.cfg)["restart"]
        if not r["enabled"] or not ctrl.started_at:
            return None
        if r["mode"] == "interval":
            t = max(ctrl.started_at, st.last_fire) + every_seconds(r)
            lead = max(r.get("warn") or [1]) * 60 + 15
            return max(t, now + lead)   # always leave time for the warnings
        times = r.get("times") or []
        if not times:
            return None
        # not within 5 minutes of the server starting
        return next_daily(times, max(now, ctrl.started_at + 300, st.last_fire + 1))

    def start_countdown(self, ctrl, minutes):
        """Start a restart countdown of `minutes` now (the "Restart with Countdown…" button)."""
        st = self._st(ctrl)
        st.target = time.time() + minutes * 60
        st.manual = True
        st.warned, st.counted = set(), set()
        st.key = None
        self._warn_now(ctrl, st, st.target - time.time())

    def cancel(self, ctrl, tell_players=True):
        """Call off the coming restart. The schedule carries on from the cancelled time, so the next
        one is the following occurrence. tell_players sends "The restart has been cancelled.".
        """
        st = self._st(ctrl)
        if st.target is None:
            return
        st.last_fire = st.target       # the schedule carries on from here
        st.target, st.manual, st.key = None, False, None
        st.warned, st.counted = set(), set()
        if tell_players and ctrl.proc is not None:
            self.send(ctrl, {"name": "Restart cancelled", "show": "chat",
                             "runs": [{"text": "The restart has been cancelled.", "color": "green"}]})

    def countdown_left(self, ctrl):
        """Seconds until a restart that is being warned about now, else None."""
        st = self._st(ctrl)
        if st.target is None or ctrl.state != State.RUNNING:
            return None
        r = plan(ctrl.cfg)["restart"]
        warn = max(r.get("warn") or [0]) * 60
        left = st.target - time.time()
        return left if st.manual or left <= max(warn, 10 if r.get("countdown") else 0) else None

    def _warn_now(self, ctrl, st, left):
        """Send one warning straight away (used when a countdown starts)."""
        r = plan(ctrl.cfg)["restart"]
        marks = [m for m in r.get("warn", []) if left <= m * 60 + 1]
        if marks:
            st.warned.update(marks)
        if left > 10:
            self.send(ctrl, self.template(r.get("warn_template")), left)

    def _tick_restart(self, ctrl, now):
        """Move a server's restart countdown along (called a few times a second).

        Works out the restart time when needed, sends each warning as its time is reached, sends
        the 10-second countdown, and when the time is up calls the restart callback (or just logs
        it if automatic restart is off). Anything planned is dropped when the server isn't
        running.
        """
        st = self._st(ctrl)
        if ctrl.state != State.RUNNING:
            # stopped (or restarting) by hand: any countdown is off
            st.target, st.key, st.manual = None, None, False
            st.warned, st.counted = set(), set()
            return
        r = plan(ctrl.cfg)["restart"]
        if not st.manual:
            key = self._restart_key(ctrl, r)
            if key != st.key or st.target is None:
                st.key = key
                st.target = self.next_restart(ctrl, now)
                st.warned, st.counted = set(), set()
                if st.target is None:
                    return
                left = st.target - now
                # already inside the warning time (e.g. just switched on): mark what has passed
                passed = [m for m in r.get("warn", []) if left <= m * 60]
                st.warned.update(passed)
                if passed and left > 10:
                    self.send(ctrl, self.template(r.get("warn_template")), left)
            if st.target is None:
                return
        left = st.target - now
        crossed = [m for m in r.get("warn", []) if left <= m * 60 and m not in st.warned]
        if crossed:
            st.warned.update(crossed)
            if left > 10:
                self.send(ctrl, self.template(r.get("warn_template")), min(crossed) * 60
                          if abs(left - min(crossed) * 60) < 3 else left)
        if r.get("countdown") and 0 < left <= 10.2:
            s = max(1, math.ceil(left - 0.2))
            if s not in st.counted:
                st.counted.update(range(s, 11))
                tpl = self.template(r.get("countdown_template"))
                self.send(ctrl, tpl, s, quiet=s not in (10, 1))
        if left <= 0:
            manual = st.manual
            st.last_fire = st.target
            st.target, st.manual, st.key = None, False, None
            st.warned, st.counted = set(), set()
            if manual or r.get("do_restart", True):
                self.restart_cb(ctrl)
            else:
                ctrl.info("Scheduled restart time reached. Automatic restart is off, so the server keeps running.")

    # ---- repeating messages ----------------------------------------------------
    def _tick_messages(self, ctrl, now):
        """Send repeating messages that are due.

        Each message remembers when it was last sent ("last", saved in the settings, so long
        intervals like days survive app restarts). Nothing is sent in the first 90 seconds after
        the server starts, so players aren't greeted by a burst of messages.
        """
        msgs = plan(ctrl.cfg)["messages"]
        changed = False
        for m in msgs:
            if not m.get("enabled", True):
                continue
            if m.get("last") is None:
                m["last"] = now
                changed = True
                continue
            if now - m["last"] < every_seconds(m):
                continue
            # wait until the server has been up a little while
            if ctrl.state != State.RUNNING or not ctrl.started_at or now - ctrl.started_at < 90:
                continue
            m["last"] = now
            changed = True
            if m.get("only_players", True) and not ctrl.players:
                continue
            self.send(ctrl, self.template(m.get("template")))
        if changed:
            self.save()

    # ---- join messages -----------------------------------------------------------
    def known_players(self, ctrl):
        """Names that have joined before (for "only the first time"). Java servers already
        remember everyone who joined in usercache.json, so start from that."""
        p = plan(ctrl.cfg)
        if "seen" not in p:
            seen = []
            if ctrl.cfg["type"] == "java":
                try:
                    with open(os.path.join(ctrl.directory, "usercache.json")) as f:
                        seen = sorted({e["name"] for e in json.load(f) if e.get("name")})
                except (OSError, ValueError, TypeError, KeyError):
                    pass
            p["seen"] = seen
        return p["seen"]

    def on_join(self, ctrl, player):
        """A player has joined (Java) or appeared in the world (Bedrock)."""
        from gi.repository import GLib
        seen = self.known_players(ctrl)
        first = player not in seen
        if first:
            seen.append(player)
            self.save()
        for m in plan(ctrl.cfg)["join"]:
            if not m.get("enabled", True) or (m.get("first_only") and not first):
                continue
            tpl = self.template(m.get("template"))
            to_player = m.get("to", "player") == "player"

            def go(tpl=tpl, to_player=to_player):
                """After the wait: send the message, if the player is still online."""
                if player in ctrl.players:    # still here
                    self.send(ctrl, tpl, player=player, to_player=to_player, force=True)
                return False
            GLib.timeout_add(int(max(0, float(m.get("delay", 3))) * 1000), go)

    def tick(self, ctrls):
        """Check every server's schedule. Called by the app about four times a second."""
        now = time.time()
        for ctrl in ctrls:
            try:
                self._tick_restart(ctrl, now)
                self._tick_messages(ctrl, now)
            except Exception as e:   # a bad setting must never stop the app's timer
                ctrl.info(f"Schedule problem: {e}")
