# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Scheduled messages, scheduled restarts, play time (see playtime.py) and backups (making,
listing, checking, restoring).

Message templates are shared by all servers (AppConfig.data["templates"]). Each server's own
plan lives in its config under "schedule":

    {"messages": [{"id", "template", "every", "unit", "enabled", "only_players", "last"}],
     "restart":  {"enabled", "mode": "interval"|"daily", "every", "unit", "times": ["04:00"],
                  "warn": [30, 10, 5, 1], "warn_template", "countdown", "countdown_template",
                  "do_restart"},
     "backup":   {"world", "config"},
     "playtime": {see playtime.py}}

and its backup folder and how many automatic backups to keep are "backup_dir" and "backup_keep".
"""

import glob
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
import playtime as PT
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
        {"id": "playtime-warning", "name": "Play time warning", "show": "chat", "runs": [
            {"text": "[Server] ", "color": "gold", "bold": True},
            {"text": "Play time ends in ", "color": "yellow"},
            {"text": "{time}", "color": "red", "bold": True},
            {"text": ". Time to finish up and find a safe spot!", "color": "yellow"}]},
        {"id": "playtime-countdown", "name": "Play time countdown", "show": "chat", "runs": [
            {"text": "Play time ends in ", "color": "red"},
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
    pt = s.setdefault("playtime", {})
    for k, v in PT.default().items():
        pt.setdefault(k, v)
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
# A small description of the backup, stored first in every archive made since restoring was added:
# {"format", "server_id", "server_name", "edition", "world" (its path in the archive, or None),
#  "settings" (bool), "created" (ISO time), "files", "bytes" (uncompressed size of the files)}
INFO_NAME = "mc-server-manager-backup.json"
# How backups are named: <server>-<kind>-<what>-<YYYYmmdd-HHMMSS>.tar.gz
BACKUP_RE = re.compile(r"^(?P<name>.+)-(?P<kind>auto|manual|prerestore)-(?P<what>world\+settings|world|settings)"
                       r"-(?P<stamp>\d{8}-\d{6})\.tar\.gz$")
KIND_LABEL = {"auto": "Automatic", "manual": "Made by hand", "prerestore": "Made before a restore"}
WHAT_LABEL = {"world+settings": "World and settings", "world": "World only", "settings": "Settings only"}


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


def make_backup(ctrl, world=True, config=True, auto=True, progress=None, kind=None):
    """Archive the world and/or the settings into the backup folder, check the archive, and
    (for automatic backups) remove the oldest ones beyond the number to keep.

    kind names the backup in its file name: "auto" or "manual" (from auto) by default, or
    "prerestore" for the copy made just before restoring another backup.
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
    kind = kind or ("auto" if auto else "manual")
    dest = os.path.join(dest_dir, f"{_safe(cfg['name'])}-{kind}-{what}-{stamp}.tar.gz")
    part = dest + ".part"
    expected = {}
    settings = json.dumps(cfg, indent=2).encode() if config else None
    try:
        done = 0
        info_data = json.dumps({
            "format": 1, "server_id": cfg.get("id"), "server_name": cfg.get("name"), "edition": cfg["type"],
            "world": os.path.relpath(ctrl.world_dir(), root) if world else None, "settings": bool(config),
            "created": datetime.now().isoformat(timespec="seconds"), "files": len(files), "bytes": total,
        }, indent=2).encode()
        with tarfile.open(part, "w:gz", compresslevel=6) as tar:
            # the description goes first, so it can be read without unpacking the whole archive
            info = tarfile.TarInfo(INFO_NAME)
            info.size = len(info_data)
            info.mtime = time.time()
            tar.addfile(info, io.BytesIO(info_data))
            expected[INFO_NAME] = len(info_data)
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

    Only files named "<server>-auto-…tar.gz" (with exactly this server's name) are ever deleted,
    so manual backups, other servers' backups and anything else in the folder are safe. Returns how many were removed.
    """
    keep = int(cfg.get("backup_keep", 10))
    if keep <= 0:
        return 0
    d = backup_dir(cfg)
    safe = _safe(cfg["name"])

    def mine_auto(f):
        """True for this server's automatic backups (the name must match exactly, so another
        server called e.g. "Survival-auto" sharing the folder is never touched)."""
        m = BACKUP_RE.match(f)
        return bool(m) and m["name"] == safe and m["kind"] == "auto"
    try:
        mine = [os.path.join(d, f) for f in os.listdir(d) if mine_auto(f)]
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


def backup_folders(cfg):
    """The folders that may hold this server's backups: the chosen one, and the server's own
    backups folder (where backups made before a different folder was chosen still are)."""
    own = os.path.join(cfg["dir"], "backups")
    out = [backup_dir(cfg)]
    if os.path.realpath(own) != os.path.realpath(out[0]):
        out.append(own)
    return out


def list_backups(cfg):
    """This server's backups, newest first.

    Each is a dict: path, file (its name), kind ("auto", "manual", "prerestore"), what
    ("world+settings", "world", "settings"), when (a datetime, from the name) and size (bytes).
    Every backup in the server's own backups folder is the server's. A folder the user chose
    may be shared by several servers, so there only files named after this server count.
    """
    own = os.path.realpath(os.path.join(cfg["dir"], "backups"))
    safe = _safe(cfg["name"])
    seen, out = set(), []
    for d in backup_folders(cfg):
        try:
            names = os.listdir(d)
        except OSError:
            continue
        shared = os.path.realpath(d) != own
        for f in names:
            m = BACKUP_RE.match(f)
            if not m or (shared and m["name"] != safe):
                continue
            path = os.path.join(d, f)
            real = os.path.realpath(path)
            if real in seen or not os.path.isfile(path):
                continue
            seen.add(real)
            try:
                when = datetime.strptime(m["stamp"], "%Y%m%d-%H%M%S")
                size = os.path.getsize(path)
            except (ValueError, OSError):
                continue
            out.append({"path": path, "file": f, "kind": m["kind"], "what": m["what"],
                        "when": when, "size": size})
    out.sort(key=lambda b: b["when"], reverse=True)
    return out


def delete_backup(path):
    """Delete a backup file for good (not to the trash, so the space is really freed)."""
    os.remove(path)


def _part_of(name, edition):
    """Which part of a backup an archive member belongs to: "info" (the description), "app" (this
    app's settings for the server, kept for reference only), "settings" or "world"."""
    if name == INFO_NAME:
        return "info"
    if name == SETTINGS_NAME:
        return "app"
    if name.split("/", 1)[0] in CONFIG_FILES[edition]:
        return "settings"
    return "world"


def _safe_rel(name):
    """An archive member's name as a relative path, or None if it would point outside the folder
    it's unpacked into (an absolute path or "..")."""
    if name.startswith("/"):
        return None
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return None
    return os.path.join(*parts)


def inspect_backup(path, edition, progress=None):
    """Read a whole backup to check it before restoring, and find out what's in it.

    Every file is read back (gzip checks its checksum on the way), so a damaged backup is found
    here, before anything on the server is changed. progress(done, total) is called with the
    compressed bytes read. Raises RuntimeError if the backup is damaged or from the other
    edition. Returns a dict:
      world           the world folder's path inside the archive ("world", "worlds/Bedrock
                      level"), or None if there's no world
      world_files, world_bytes          how many files the world has, and their size
      settings_files  [(name, size)] of the settings files; settings_bytes their total size
      info            the backup's description (INFO_NAME), or None for older backups
    """
    total = os.path.getsize(path)
    info, files = None, []
    try:
        with open(path, "rb") as raw, gzip.GzipFile(fileobj=raw) as gz, \
                tarfile.open(fileobj=gz, mode="r|") as tar:
            for m in tar:
                if not m.isfile():
                    continue
                if _safe_rel(m.name) is None:
                    raise RuntimeError(f"The backup contains an unsafe path ({m.name}), so it won't be used.")
                f = tar.extractfile(m)
                n = 0
                data = b""
                while True:
                    chunk = f.read(1 << 20)
                    if not chunk:
                        break
                    n += len(chunk)
                    if m.name == INFO_NAME and n < 1 << 20:
                        data += chunk
                    if progress:
                        progress(raw.tell(), total)
                if n != m.size:
                    raise RuntimeError(f"{m.name} is damaged in the backup.")
                if m.name == INFO_NAME:
                    try:
                        info = json.loads(data)
                    except ValueError:
                        info = None
                files.append((m.name, m.size))
            while gz.read(1 << 20):   # to the very end, so gzip checks the checksum
                pass
    except (tarfile.TarError, OSError, EOFError, zlib.error) as e:
        raise RuntimeError(f"The backup can't be read; it may be damaged ({e}).")

    other = "Bedrock" if edition == "java" else "Java"
    wrong_edition = RuntimeError(f"This is a backup of a {other} Edition server, so it can't be restored here.")
    if isinstance(info, dict) and info.get("edition") and info["edition"] != edition:
        raise wrong_edition
    world_files = [(n, sz) for n, sz in files if _part_of(n, edition) == "world"]
    settings_files = [(n, sz) for n, sz in files if _part_of(n, edition) == "settings"]
    prefix = info.get("world") if isinstance(info, dict) else None
    if world_files:
        in_worlds = [n.startswith("worlds/") for n, _ in world_files]
        if (edition == "bedrock" and not all(in_worlds)) or (edition == "java" and all(in_worlds)):
            raise wrong_edition
        if not prefix:   # older backups: the world folder is the first one (two for Bedrock: worlds/<name>)
            depth = 2 if edition == "bedrock" else 1
            tops = {"/".join(n.split("/")[:depth]) for n, _ in world_files}
            if len(tops) != 1:
                raise RuntimeError("The backup's files don't look like a single world.")
            prefix = tops.pop()
        if any(not n.startswith(prefix + "/") for n, _ in world_files):
            raise RuntimeError("The backup's files don't look like a single world.")
    return {"world": prefix if world_files else None,
            "world_files": len(world_files), "world_bytes": sum(sz for _, sz in world_files),
            "settings_files": settings_files, "settings_bytes": sum(sz for _, sz in settings_files),
            "info": info}


def _swap(new, target, old):
    """Put the folder new in target's place. What was at target is moved to old (deleted later
    with the temporary folder); if the move fails, the current one is put back."""
    os.makedirs(os.path.dirname(target), exist_ok=True)
    had = os.path.lexists(target)
    if had:
        os.rename(target, old)
    try:
        os.rename(new, target)
    except OSError:
        if had:
            os.rename(old, target)
        raise


def restore_backup(ctrl, path, scan, world=True, settings=True, safety=True, progress=None, say=None):
    """Restore a backup into a stopped server (runs in a worker thread).

    scan is inspect_backup's result for path. world/settings choose what to restore; safety
    first backs up what is about to be replaced (a "prerestore" backup, so the restore can be
    undone). say(text) reports each step.

    The server folder doesn't grow: the backup is unpacked into a temporary folder inside the
    server folder (same drive, so moving is instant), then swapped in, and the replaced world is
    deleted. Until the swap nothing on the server has changed, so a damaged archive or a full
    disk leaves the server as it was. The world goes into the server's current world folder; if
    the settings are restored too, into the folder the backup came from, to match the restored
    server.properties. This app's own settings for the server are not changed.
    Returns a short summary. Raises RuntimeError when something goes wrong.
    """
    root = ctrl.directory
    edition = ctrl.cfg["type"]
    say = say or (lambda _text: None)
    world = world and scan["world"] is not None
    settings = settings and bool(scan["settings_files"])
    if not (world or settings):
        raise RuntimeError("Nothing to restore.")
    target = None
    if world:
        target = os.path.join(root, scan["world"]) if settings else ctrl.world_dir()
        real_root = os.path.realpath(root)
        if not os.path.realpath(target).startswith(real_root + os.sep):
            raise RuntimeError(f"The world folder {target} is outside the server folder.")

    # leftovers of a restore that was interrupted (e.g. the computer turned off)
    for old in glob.glob(os.path.join(root, ".restore-*")):
        shutil.rmtree(old, ignore_errors=True)

    # 1. a copy of what is about to be replaced
    if safety:
        cur_world = world and os.path.isdir(ctrl.world_dir())
        cur_settings = settings and any(os.path.exists(os.path.join(root, n)) for n in CONFIG_FILES[edition])
        if cur_world or cur_settings:
            say("Backing up the current server first, so this restore can be undone…")
            say(make_backup(ctrl, cur_world, cur_settings, auto=False, progress=progress, kind="prerestore"))

    # 2. room to unpack next to the server
    need = (scan["world_bytes"] if world else 0) + (scan["settings_bytes"] if settings else 0)
    free = shutil.disk_usage(root).free
    if free < need + 50 * 1048576:
        raise RuntimeError(f"Not enough free disk space: {core.fmt_bytes(free)} free, restoring needs about "
                           f"{core.fmt_bytes(need + 50 * 1048576)}. Delete some old backups or other files.")

    # 3. unpack into a temporary folder, then swap
    tmp = os.path.join(root, f".restore-{uuid.uuid4().hex[:8]}")
    os.makedirs(tmp)
    try:
        say("Unpacking the backup…")
        total = os.path.getsize(path)
        counts = {"world": 0, "settings": 0}
        with open(path, "rb") as raw, gzip.GzipFile(fileobj=raw) as gz, \
                tarfile.open(fileobj=gz, mode="r|") as tar:
            for m in tar:
                if not m.isfile():
                    continue
                part = _part_of(m.name, edition)
                if part == "world" and world:
                    rel = _safe_rel(m.name[len(scan["world"]) + 1:])
                elif part == "settings" and settings:
                    rel = _safe_rel(m.name)
                else:
                    continue
                if rel is None:
                    raise RuntimeError(f"The backup contains an unsafe path ({m.name}).")
                dest = os.path.join(tmp, part, rel)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with open(dest, "wb") as out:
                    shutil.copyfileobj(tar.extractfile(m), out, 1 << 20)
                os.chmod(dest, (m.mode & 0o777) | 0o600)
                os.utime(dest, (m.mtime, m.mtime))
                counts[part] += 1
                if progress:
                    progress(raw.tell(), total)
            while gz.read(1 << 20):   # to the end, so gzip checks the checksum
                pass
        if (world and counts["world"] != scan["world_files"]) or \
                (settings and counts["settings"] != len(scan["settings_files"])):
            raise RuntimeError("The backup changed since it was checked. Nothing was restored.")

        if world:
            say("Putting the restored world in place…")
            _swap(os.path.join(tmp, "world"), target, os.path.join(tmp, "old-world"))
        if settings:
            sdir = os.path.join(tmp, "settings")
            for name in sorted(os.listdir(sdir)):
                new, cur = os.path.join(sdir, name), os.path.join(root, name)
                if os.path.isdir(new):
                    _swap(new, cur, os.path.join(tmp, "old-" + name))
                else:
                    os.replace(new, cur)
    except (tarfile.TarError, EOFError, zlib.error) as e:
        raise RuntimeError(f"The backup can't be read; it may be damaged ({e}). Nothing was restored.")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)   # the replaced world goes with it
    parts = " and ".join(p for p, on in (("the world", world), ("the settings", settings)) if on)
    return f"Restored {parts} from {os.path.basename(path)}."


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
        self.last_error = None    # the last problem reported, so it isn't repeated every tick
        # play time (see playtime.py)
        self.play_target = None   # when play time ends for this server (it's stopped or players kicked)
        self.play_warned = set()
        self.play_counted = set()
        self.kicked = {}          # player in lower case -> when they were last kicked


class Scheduler:
    """Called a few times a second. Sends due messages and runs restart countdowns.

    templates() returns the shared template list; save() stores the config;
    restart(ctrl) is called when a restart's time is up."""

    def __init__(self, templates, save, restart, notify=None, play_start=None, play_stop=None):
        """See the class text for the three callbacks. notify is optional and currently unused.
        play_start(ctrl) starts a server when its play time begins, play_stop(ctrl, backup) stops
        it when play time ends (mode "stop"; backup: back it up once stopped)."""
        self.templates, self.save, self.restart_cb = templates, save, restart
        self.notify = notify or (lambda ctrl, text: None)
        self.play_start = play_start or (lambda ctrl: ctrl.start())
        self.play_stop = play_stop or (lambda ctrl, backup: ctrl.stop())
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
                if self._restart_in_play_end(ctrl, st.target):
                    ctrl.info(f"The scheduled restart {PT.say_when(st.target, now)} is skipped: play time "
                              "ends then, and the server stops anyway.")
                    st.last_fire, st.target, st.key = st.target, None, None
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

    # ---- play time ---------------------------------------------------------------
    def _restart_in_play_end(self, ctrl, when):
        """True if a scheduled restart at `when` falls in the last minutes of play time (or after
        it) on a server that play time stops: it would only be stopped again straight after."""
        p = plan(ctrl.cfg)["playtime"]
        st = self._st(ctrl)
        if not p["enabled"] or p["mode"] != "stop" or st.play_target is None:
            return False
        return when >= st.play_target - (max(p.get("warn") or [0]) + 5) * 60

    @staticmethod
    def play_state(ctrl):
        """What the scheduler remembers about a server's play time between app starts."""
        return ctrl.cfg.setdefault("play_state", {})

    def _play_reset(self, st):
        """Forget a play time countdown."""
        st.play_target = None
        st.play_warned, st.play_counted = set(), set()

    def started_by_hand(self, ctrl, now=None):
        """A server is being started by hand (from the desktop app) outside play time: it runs
        until the end of the next play time. Returns that time (None if there's none)."""
        now = time.time() if now is None else now
        p = plan(ctrl.cfg)["playtime"]
        end = PT.next_end(p, now)
        self.play_state(ctrl)["override"] = end
        self.save()
        return end

    def play_closed(self, ctrl, now=None):
        """True if a server's play time is on, it stops the server, and it's outside play time
        now (so only the desktop app may start it)."""
        p = plan(ctrl.cfg)["playtime"]
        if not p["enabled"] or p["mode"] != "stop" or not p["slots"]:
            return False
        return not PT.state(p, time.time() if now is None else now)[0]

    def play_left(self, ctrl, now=None):
        """Seconds until play time ends, while players are being warned about it, else None."""
        st = self._st(ctrl)
        if st.play_target is None or ctrl.state != State.RUNNING:
            return None
        p = plan(ctrl.cfg)["playtime"]
        left = st.play_target - (time.time() if now is None else now)
        lead = max(max(p.get("warn") or [0]) * 60, 10 if p.get("countdown") else 0)
        return max(0.0, left) if left <= lead else None

    def play_info(self, ctrl, now=None):
        """Play time as windows show it: {"on", "mode", "open", "start", "end", "left", "ends", "text"}."""
        now = time.time() if now is None else now
        p = plan(ctrl.cfg)["playtime"]
        if not p["enabled"] or not p["slots"]:
            return {"on": False, "text": PT.status_text(p, now)}
        is_open, start, end = PT.state(p, now)
        st = self._st(ctrl)
        return {"on": True, "mode": p["mode"], "open": is_open, "start": start, "end": end,
                "ends": st.play_target if ctrl.state == State.RUNNING else None,
                "left": self.play_left(ctrl, now), "text": PT.status_text(p, now)}

    def _tick_playtime(self, ctrl, now):
        """Move a server's play time along: start it when play time begins (mode "stop"), warn
        players before it ends and count down, then stop the server or kick the players."""
        st = self._st(ctrl)
        p = plan(ctrl.cfg)["playtime"]
        if not p["enabled"] or not p["slots"]:
            return self._play_reset(st)
        is_open, start, end = PT.state(p, now)
        ps = self.play_state(ctrl)
        if p["mode"] == "stop" and is_open and ps.get("opened") != start:
            # play time has begun: start the server, once (not again if it's stopped by hand)
            ps["opened"] = start
            ps.pop("override", None)
            self.save()
            if ctrl.proc is None and ctrl.state == State.STOPPED:
                ctrl.info(f"Play time has started: starting the server. It stops {PT.say_when(end, now)}.")
                self.play_start(ctrl)
        if ctrl.state != State.RUNNING:
            return self._play_reset(st)
        if p["mode"] == "kick" and not is_open:
            return self._kick_outsiders(ctrl, p, st, now)
        # when play time ends for the players on now
        if is_open:
            target = end
        elif (ps.get("override") or 0) > now:
            target = ps["override"]        # started by hand outside play time
        else:
            # running outside play time without being started for it (play time was just turned
            # on, or the app was closed when it ended): warn, then stop
            target = st.play_target if st.play_target and st.play_target > now - 1 else \
                now + max(p.get("warn") or [1]) * 60
        if target != st.play_target:
            st.play_target = target
            # warnings whose time has already passed: one warning now instead
            st.play_warned = {m for m in p.get("warn", []) if target - now < m * 60 - 2}
            st.play_counted = set()
            if st.play_warned and target - now > 10:
                self.send(ctrl, self.template(p.get("warn_template")), target - now)
        left = target - now
        crossed = [m for m in p.get("warn", []) if left <= m * 60 and m not in st.play_warned]
        if crossed:
            st.play_warned.update(crossed)
            if left > 10:
                self.send(ctrl, self.template(p.get("warn_template")),
                          min(crossed) * 60 if abs(left - min(crossed) * 60) < 3 else left)
        if p.get("countdown") and 0 < left <= 10.2:
            s = max(1, math.ceil(left - 0.2))
            if s not in st.play_counted:
                st.play_counted.update(range(s, 11))
                self.send(ctrl, self.template(p.get("countdown_template")), s, quiet=s not in (10, 1))
        if left > 0:
            return
        self._play_reset(st)
        ps.pop("override", None)
        self.save()
        if p["mode"] == "stop":
            ctrl.info("Play time is over: stopping the server.")
            self.play_stop(ctrl, p.get("backup", True))
        # mode "kick": the next tick is outside play time and kicks the players

    def _kick_outsiders(self, ctrl, p, st, now):
        """Outside play time (mode "kick"): kick everyone online who isn't always allowed."""
        self._play_reset(st)
        reason = None
        for player in list(ctrl.players):
            if PT.allowed(p, player):
                continue
            key = player.lower()
            if now - st.kicked.get(key, -PT.KICK_AGAIN) < PT.KICK_AGAIN:
                continue
            st.kicked[key] = now
            reason = reason or PT.kick_reason(p, now)
            cmd = PT.kick_command(ctrl.cfg["type"], player, reason)
            if cmd and ctrl.send(cmd, echo=False):
                ctrl.log(f"[Play time] Kicked {player}: it's outside play time.", "sys")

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
                self._tick_playtime(ctrl, now)
                self._tick_restart(ctrl, now)
                self._tick_messages(ctrl, now)
            except Exception as e:   # a bad setting must never stop the app's timer
                # report each problem once, not four times a second
                msg = f"Schedule problem: {e}"
                if self._st(ctrl).last_error != msg:
                    self._st(ctrl).last_error = msg
                    ctrl.info(msg)
