# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The shared action layer: everything that can be done to the servers, in one place.

The background service (service.py) creates one Host. The Host owns the servers (one
core.ServerController each), the scheduler, backups and packs, and keeps them running whether or
not a window is open. The desktop app and the web portal never touch servers or their files
themselves: they ask the Host to run named actions ("server.start", "backups.restore"…) and
listen to the events it sends back (console lines, state changes, progress…).

Each action is registered with the permission it needs (see PERMS). A Session says who is asking
and what they may do: the desktop app's owner may do everything, including the few "local"
actions that only make sense on this computer (any folder, a specific Java program); portal users
get the permissions given to them. Every parameter that comes in is checked here, so a portal
user can only do what the action allows, with values that make sense; items such as backups and
packs are named, never given as paths.

Actions return JSON-friendly values. Jobs (downloads, backups, restores…) answer later, when they
finish, and can report progress on the way.
"""

import collections
import json
import os
import re
import shutil
import threading
import time
import traceback
import uuid as uuidlib
from datetime import datetime

from gi.repository import GLib

import completion
import core
import kits as K
import netinfo
import packs
import playtime as PT
import schedule as S
import users as U
import version
from core import State

# --------------------------------------------------------------------------
# Permissions
# --------------------------------------------------------------------------

# Every permission an action can need, with the text shown when choosing a user's permissions.
PERMS = {
    "view": "See the server: status, console, players, settings, packs, schedules and backups",
    "power": "Start, stop and restart the server (also restart countdowns)",
    "kill": "Force kill a server that doesn't respond",
    "command": "Send console commands (can be limited to a list of commands)",
    "settings": "Change server.properties and the app's options for the server",
    "packs": "Add, remove and switch data packs, resource packs and add-ons",
    "schedule": "Change repeating messages, join messages and restart schedules",
    "templates": "Change the message templates (shared by all servers)",
    "kits": "Make and change kits, choose who may claim them, and give them to players",
    "playtime": "Change play times: when the server may run or players may be on it. Without "
                "this, the server can't be started outside play time from the portal",
    "backup.create": "Make backups",
    "backup.restore": "Restore backups",
    "backup.delete": "Delete backups",
    "backup.settings": "Change what scheduled backups include and how many are kept",
    "update": "Update the server software",
    "create": "Set up new servers",
    "remove": "Remove servers from the list (their files are kept)",
    "audit": "See the activity log (who did what, and when)",
    "users": "Add, change and remove portal users (only giving permissions, servers and commands "
             "they have themselves)",
}
# Not given to users directly: seeing the user list (comes with "users", and the desktop owner has it)
USERS_VIEW = "users.view"
# Not written to the activity log: they only look things up
NO_AUDIT = {"versions.java", "versions.bedrock", "backups.inspect", "server.note"}
PUBLIC_IP_KEEP = 600      # seconds the public address is remembered
CHECK_START_LIMIT = 600   # seconds a check start (after an update) may take
CHECK_START_LINES = 300   # warnings and errors it keeps
QUIET_PERMS = {"view", USERS_VIEW, "audit"}
# Things only the desktop app's owner may do: they reach outside the servers' own folders (any
# folder on the computer, a Java program of their choice, writing to the console as the app).
LOCAL = "local"

# When the system service runs them (remote access set up), folders must be inside its own
# folder, the only place it may write to; files to import come through the incoming folder.
SYSTEM = os.environ.get("MCSM_SYSTEM") == "1"
SYSTEM_DATA = os.path.dirname(core.DEFAULT_SERVERS_DIR.rstrip("/")) if SYSTEM else None
SPOOL = os.environ.get("MCSM_SPOOL") if SYSTEM else None


def inside(path, folder):
    """True if path (followed through any links) is folder or inside it."""
    real, base = os.path.realpath(path), os.path.realpath(folder)
    return real == base or real.startswith(base + os.sep)


def check_folder(path, what):
    """Refuse a folder the system service can't use (ActionError)."""
    if SYSTEM and path and not inside(path, SYSTEM_DATA):
        raise ActionError(f"With remote access set up, the {what} must be inside {SYSTEM_DATA}.")


class Session:
    """Who is asking, and what they may do.

    perms: the permissions they have (a set of PERMS keys, plus LOCAL for the desktop owner).
    servers: the server ids they may see and act on (None = all). commands: the console commands
    they may send (None = any; otherwise a set of command names such as {"say", "kick"}).
    """

    def __init__(self, name, perms, servers=None, commands=None, user=None, root=False):
        """See the class docstring. user: the portal user's name (their permissions are kept up
        to date from the user list on every action). root: the system's administrator, through
        the set-up helper after the owner typed their password."""
        self.id = uuidlib.uuid4().hex[:12]
        self.name = name
        self.user = user
        self.root = root
        self.epoch = self.rev = None
        self.revoked = False
        self.set_grants(perms, servers, commands)

    def set_grants(self, perms, servers, commands):
        """What this session may do (see the class docstring)."""
        self.perms = set(perms)
        if "users" in self.perms:
            self.perms.add(USERS_VIEW)
        self.servers = None if servers is None else set(servers)
        self.commands = None if commands is None else {c.lower() for c in commands}

    def can(self, perm, sid=None):
        """True if this session has perm (for server sid, if given)."""
        if perm not in self.perms:
            return False
        return sid is None or self.servers is None or sid in self.servers

    def may_send(self, command):
        """True if the console command (its first word) is one this session may send."""
        if self.commands is None:
            return True
        word = command.lstrip("/").split(maxsplit=1)[0].lower() if command.strip("/ ") else ""
        return word in self.commands


# server.properties settings that open another way to run console commands (RCON, the query
# port, Java's management server): only the desktop app may change them, so a portal user's
# command list (or lack of the "command" permission) can't be got around.
LOCAL_PROP_PREFIXES = ("rcon.", "query.", "management-server")
LOCAL_PROPS = {"enable-rcon", "enable-query"}
# ... and the ones holding passwords, which portal users never see
SECRET_PROPS = {"rcon.password", "management-server-secret", "management-server-tls-keystore-password"}
# The app's options for a server that are folders or programs on this computer: not shown to
# portal users
PATH_CFG_KEYS = ("dir", "java_path", "backup_dir")
SECRET_CFG_KEYS = ("kit_token",)   # the Bedrock kit add-on's token: an add-on that knew it could pose as players


def local_prop(key):
    """True if a server.properties key can only be changed from the desktop app."""
    return key in LOCAL_PROPS or key.startswith(LOCAL_PROP_PREFIXES)


def props_for(session, props):
    """A props snapshot as this session may see it (no passwords, unless it's the desktop)."""
    if props is None or session.can(LOCAL):
        return props
    values = {k: v for k, v in props["values"].items() if k not in SECRET_PROPS}
    return dict(props, values=values, order=[k for k in props["order"] if k not in SECRET_PROPS])


def cfg_for(session, cfg):
    """A server's app options as this session may see them (no folders or programs on this
    computer, unless it's the desktop)."""
    if cfg is None or session.can(LOCAL):
        return cfg
    return {k: v for k, v in cfg.items() if k not in PATH_CFG_KEYS and k not in SECRET_CFG_KEYS}


def snapshot_for(session, snap):
    """A server snapshot (Host.snapshot) as this session may see it."""
    if session.can(LOCAL):
        return snap
    return dict(snap, cfg=cfg_for(session, snap["cfg"]), props=props_for(session, snap["props"]))


def upload_prefix(session):
    """The start of the name of the incoming folders a portal session's uploads go in."""
    return f"web-{session.id}-"


def event_for(session, ev):
    """The event as this session may see it, or None if it's about a server it can't see."""
    sid = ev.get("id") if ev.get("ev") in ("server", "cfg", "stats", "notice") else None
    if sid is not None and not session.can("view", sid):
        return None
    if ev.get("ev") == "servers" and "added" in ev:
        if not session.can("view", ev["added"]["cfg"]["id"]):
            return None
        return dict(ev, added=snapshot_for(session, ev["added"]))
    if ev.get("ev") == "tick" and session.servers is not None:
        return dict(ev, sched={k: v for k, v in ev["sched"].items() if k in session.servers})
    if "props" in ev and ev.get("ev") == "server":
        ev = dict(ev, props=props_for(session, ev["props"]))
    if ev.get("ev") == "cfg":
        ev = dict(ev, cfg=cfg_for(session, ev["cfg"]))
    return ev


def owner_session(name="desktop"):
    """A session for the desktop app's owner: every permission except changing portal users,
    which goes through the set-up helper so the owner's password is asked each time."""
    return Session(name, (set(PERMS) - {"users"}) | {LOCAL, USERS_VIEW})


def root_session(name="administrator"):
    """A session for root (the set-up helper): every permission."""
    return Session(name, set(PERMS) | {LOCAL, USERS_VIEW}, root=True)


def user_session(name, record):
    """A session for a portal user who has just signed in."""
    s = Session(name, record["perms"], record["servers"], record["commands"], user=name)
    s.epoch, s.rev = record["epoch"], record["rev"]
    return s


class ActionError(Exception):
    """A problem to show the user as is (bad input, not allowed, wrong state…)."""


# --------------------------------------------------------------------------
# The action registry
# --------------------------------------------------------------------------

class Action:
    """One registered action: its name, the permission it needs, and how it runs.

    perm is a PERMS key, LOCAL, or a function(params) giving one (for actions whose permission
    depends on what is changed). server=True: the action is about one server (params["server"]
    is its id). job=True: the handler answers later through ctx.done()/ctx.fail().
    """

    def __init__(self, name, perm, server, job, fn):
        """See the class docstring."""
        self.name, self.perm, self.server, self.job, self.fn = name, perm, server, job, fn


ACTIONS = {}


def action(name, perm, server=True, job=False):
    """Register a Host method as an action (used as a decorator)."""
    def deco(fn):
        """Remember fn under name and hand it back unchanged."""
        ACTIONS[name] = Action(name, perm, server, job, fn)
        return fn
    return deco


class Ctx:
    """What a handler gets besides its parameters: who is asking, and how to answer a job."""

    def __init__(self, session, reply, progress):
        """reply(ok, value) answers the call (once); progress(done, total, text) reports progress."""
        self.session = session
        self._reply = reply
        self._progress = progress
        self._last = 0.0
        self.answered = False

    def done(self, value=None):
        """Answer a job: it worked, with this result."""
        if not self.answered:
            self.answered = True
            self._reply(True, value)

    def fail(self, error):
        """Answer a job: it failed, with this message."""
        if not self.answered:
            self.answered = True
            self._reply(False, str(error))

    def progress(self, done, total, text=""):
        """Report a job's progress (thread-safe: may be called from a worker thread). Sent at
        most five times a second, and always when it's complete."""
        now = time.monotonic()
        if now - self._last < 0.2 and done != total:
            return
        self._last = now
        core.ui(self._progress, done, total, text)


# --------------------------------------------------------------------------
# Checking input
# --------------------------------------------------------------------------

def _str(p, key, maxlen=200, default=None, allow_empty=False):
    """params[key] as a string of at most maxlen characters (ActionError otherwise)."""
    v = p.get(key, default)
    if not isinstance(v, str) or len(v) > maxlen or (not allow_empty and not v.strip()):
        raise ActionError(f"“{key}” must be a text of up to {maxlen} characters.")
    return v


def _int(p, key, lo, hi, default=None):
    """params[key] as a whole number between lo and hi."""
    v = p.get(key, default)
    if isinstance(v, bool) or not isinstance(v, (int, float)) or int(v) != v or not lo <= v <= hi:
        raise ActionError(f"“{key}” must be a whole number from {lo} to {hi}.")
    return int(v)


def _bool(p, key, default=None):
    """params[key] as True or False."""
    v = p.get(key, default)
    if not isinstance(v, bool):
        raise ActionError(f"“{key}” must be true or false.")
    return v


def _clean_runs(runs):
    """A template's text parts, checked: text, an optional colour, and style flags."""
    if not isinstance(runs, list) or len(runs) > 200:
        raise ActionError("A template must be a list of up to 200 text parts.")
    out = []
    for r in runs:
        if not isinstance(r, dict) or not isinstance(r.get("text", ""), str) or len(r.get("text", "")) > 2000:
            raise ActionError("Each text part needs a text of up to 2000 characters.")
        part = {"text": r.get("text", "")}
        if r.get("color") in S.COLOR:
            part["color"] = r["color"]
        for s in S.STYLES:
            if r.get(s) is True:
                part[s] = True
        out.append(part)
    return out


def _clean_template(t):
    """A message template, checked (id, name, where it shows, and its text parts)."""
    if not isinstance(t, dict):
        raise ActionError("A template must be an object.")
    tid = t.get("id")
    if not isinstance(tid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", tid):
        raise ActionError("A template needs a short id (letters, digits, - and _).")
    show = t.get("show", "chat")
    if show not in [s[0] for s in S.SHOW]:
        raise ActionError("A template must show in the chat, as a title or above the hotbar.")
    return {"id": tid, "name": _str(t, "name", 100), "show": show, "runs": _clean_runs(t.get("runs", []))}


def _entry_id(m):
    """The id of a schedule entry (made if missing), checked."""
    mid = m.get("id") or S.new_id()
    if not isinstance(mid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", mid):
        raise ActionError("A schedule entry has a bad id.")
    return mid


# What the portal's pages need to know to show the same choices as the app
CONSTS = {
    "units": [u[0] for u in S.UNITS],
    "colors": [{"id": c[0], "hex": c[2], "label": c[3]} for c in S.COLORS],
    "styles": S.STYLES, "show": [list(x) for x in S.SHOW], "placeholders": [list(x) for x in S.PLACEHOLDERS],
    "perms": PERMS, "states": {"active": list(State.ACTIVE)},
    "local_props": sorted(LOCAL_PROPS), "local_prop_prefixes": list(LOCAL_PROP_PREFIXES),
    "kits": {"max_levels": K.MAX_LEVELS, "potion_items": sorted(K.POTION_ITEMS), "book": K.BOOK,
             "max_items": K.MAX_ITEMS, "max_count": K.MAX_COUNT, "max_level": K.MAX_LEVEL,
             "reserved": sorted(K.RESERVED),
             "bedrock": {"max_levels": K.BEDROCK_ENCHANTS, "potions": sorted(K.BEDROCK_POTIONS),
                         "potion_items": sorted(K.BEDROCK_POTION_ITEMS), "min": ".".join(map(str, K.BEDROCK_MIN)),
                         "content_log": K.CONTENT_LOG}},
}


# --------------------------------------------------------------------------
# The host
# --------------------------------------------------------------------------

# The app's own options for a server that actions may change: key -> (permission, checker).
CFG_KEYS = {
    "mem_min": ("settings", lambda p: _int(p, "value", 256, 131072)),
    "mem_max": ("settings", lambda p: _int(p, "value", 256, 131072)),
    "auto_restart": ("settings", lambda p: _bool(p, "value")),
    "java_path": (LOCAL, lambda p: _str(p, "value", 4096, allow_empty=True).strip()),
    "rp_mode": ("packs", lambda p: _choice(p, "value", ("host", "url"))),
    "rp_port": ("packs", lambda p: _int(p, "value", 1024, 65535)),
    "rp_address": ("packs", lambda p: _host(p)),
    "rp_url": ("packs", lambda p: _url(p)),
    "backup_dir": (LOCAL, lambda p: _str(p, "value", 4096, allow_empty=True).strip()),
    "backup_keep": ("backup.settings", lambda p: _int(p, "value", 0, 1000)),
}
# server.properties keys the Packs tab changes (need "packs", not "settings").
PACK_PROP_KEYS = {"require-resource-pack", "texturepack-required"}


def _choice(p, key, options):
    """params[key], which must be one of options."""
    v = p.get(key)
    if v not in options:
        raise ActionError(f"“{key}” must be one of: {', '.join(options)}.")
    return v


def _host(p):
    """A host name or IP address (or "" for this computer's own address)."""
    v = _str(p, "value", 253, allow_empty=True).strip()
    if v and not re.fullmatch(r"[A-Za-z0-9.:\[\]-]+", v):
        raise ActionError("The address may only have letters, digits, dots, dashes and colons.")
    return v


def _url(p):
    """A web link starting with http:// or https:// (or "")."""
    v = _str(p, "value", 2000, allow_empty=True).strip()
    if v and (not re.match(r"https?://[^\s]+$", v)):
        raise ActionError("The link must start with http:// or https:// and have no spaces.")
    return v


class Host:
    """Owns every server and runs the actions. emit(event) sends an event to every listener."""

    def __init__(self, emit):
        """Load the settings, create the servers' controllers and start the timers."""
        self.emit = emit
        self.cfg = core.AppConfig()
        if "templates" not in self.cfg.data:
            self.cfg.data["templates"] = S.default_templates()
            self.cfg.data["templates_added"] = ["welcome-player"]
            self.cfg.save()
        else:
            # templates added in later versions: offer them once (deleting one keeps it gone)
            added = self.cfg.data.setdefault("templates_added", [])
            new = [t for t in S.default_templates()
                   if t["id"] in ("welcome-player", "playtime-warning", "playtime-countdown") and t["id"] not in added]
            if new:
                have = {t["id"] for t in self.cfg.data["templates"]}
                self.cfg.data["templates"] += [t for t in new if t["id"] not in have]
                added += [t["id"] for t in new]
                self.cfg.save()
        self.scheduler = S.Scheduler(lambda: self.cfg.data["templates"], self.save, self._scheduled_restart,
                                     play_start=self._play_start, play_stop=self._play_stop)
        self._play_backup = set()  # servers to back up once play time has stopped them
        self.kits = K.Kits(self.save)
        self._kits_reload = set()  # servers whose kits changed while they were starting
        self.ctrls = {}
        self._sent = {}            # what each server's settings looked like when last sent
        self._props_mtime = {}     # server.properties modification times, to notice changes
        self._sync_pending = False
        self._by = None            # the session whose action is running (tagged on settings events)
        self._java_versions = {}   # version id -> Mojang metadata link (from versions.java)
        self._bedrock_links = {}   # "release"/"preview" -> download link (from versions.bedrock)
        self._scans = {}           # (server id, backup file) -> (file mtime, inspect result)
        self._completion_running = set()
        self._tcp = netinfo.TcpCounter()   # bytes on Java servers' game connections
        self._net_rate = netinfo.Rate()    # the computer's traffic
        self._srv_rate = {}                # server id -> netinfo.Rate
        self._srv_base = {}                # server id -> (process id, received, sent) when it started
        self.net = collections.deque(maxlen=core.STATS_SECONDS // core.STATS_INTERVAL + 5)
        self._public = None                # (time.monotonic(), public address)
        self._checks = {}                  # server id -> a check start running (see _check_start)
        portal = os.path.join(core.CONFIG_DIR, "portal")
        self.users = U.UserStore(portal) if SYSTEM else None
        self.audit = U.AuditLog(portal) if SYSTEM else None
        for s in self.cfg.servers:
            self._make_ctrl(s)
        self._sync_cfg()
        GLib.timeout_add(250, self._schedule_tick)
        GLib.timeout_add_seconds(1, self._tick)
        GLib.timeout_add_seconds(core.STATS_INTERVAL, self._sample_stats)
        GLib.timeout_add_seconds(2, self._watch_props)

    # ---- servers ---------------------------------------------------------------
    def _make_ctrl(self, cfg):
        """Create the controller for a server's settings and listen to it."""
        if cfg["type"] == "java" and not cfg.get("rp_port"):
            # a resource pack sharing port no other server uses
            used = {s.get("rp_port") for s in self.cfg.servers}
            port = packs.DEFAULT_HOST_PORT
            while port in used:
                port += 1
            cfg["rp_port"] = port
            self.cfg.save()
        c = core.ServerController(cfg, self.save)
        c.connect(self._on_ctrl)
        self.ctrls[cfg["id"]] = c
        self._props_mtime[cfg["id"]] = c.props.mtime
        return c

    def save(self):
        """Save the app settings, and tell listeners about what changed (soon, once)."""
        self.cfg.save()
        self._sync_soon()

    def _sync_soon(self):
        """Send changed settings to listeners at the next idle moment (coalesces many saves)."""
        if not self._sync_pending:
            self._sync_pending = True
            by = self._by

            def go():
                """Send them now."""
                self._sync_pending = False
                self._sync_cfg(by)
                return False
            GLib.idle_add(go)

    def _sync_cfg(self, by=None):
        """Send each server's settings, and the templates, if they changed since last sent.

        by: the session whose action changed them (so its window knows it caused the change).
        """
        for sid, c in self.ctrls.items():
            j = json.dumps(c.cfg, sort_keys=True)
            if self._sent.get(sid) != j:
                self._sent[sid] = j
                self.emit({"ev": "cfg", "id": sid, "cfg": c.cfg, "by": by})
        j = json.dumps(self.cfg.data["templates"], sort_keys=True)
        if self._sent.get("templates") != j:
            self._sent["templates"] = j
            self.emit({"ev": "templates", "templates": self.cfg.data["templates"], "by": by})

    @staticmethod
    def status(c):
        """A server's changing state, as sent with events."""
        return {"state": c.state, "running": c.proc is not None, "started_at": c.started_at,
                "last_exit": c.last_exit, "busy_label": c.busy_label, "players": list(c.players),
                "max_players": c.max_players}

    @staticmethod
    def props_snapshot(c):
        """A server's server.properties, as sent to listeners."""
        p = c.props
        return {"exists": p.exists(), "mtime": p.mtime, "values": p.values, "order": p.order, "desc": p.desc}

    def sched(self, c):
        """A server's restart countdown, for the Schedule tab and the banner, and its play time."""
        st = self.scheduler._st(c)
        return {"left": self.scheduler.countdown_left(c), "next": self.scheduler.next_restart(c),
                "target": st.target, "manual": st.manual, "warned": bool(st.warned),
                "play": self.scheduler.play_info(c)}

    def snapshot(self, c):
        """Everything a window needs to show a server, sent when it connects."""
        return {"cfg": c.cfg, "status": self.status(c), "props": self.props_snapshot(c),
                "log": [list(x) for x in c.log_lines], "stats": [list(s) for s in c.stats],
                "sched": self.sched(c)}

    def _on_ctrl(self, c, what, data):
        """Pass a controller's report on to listeners (and handle joins for join messages)."""
        sid = c.cfg["id"]
        if what == "kit":           # a player typed !kit: answered here, not shown to windows
            return self.kits.request(c, *data)
        if what == "kit_failed":
            self.kits.on_line(c, data)
            return
        if what == "kit_script":    # the Bedrock kit script: a player typed /kit, or it's ready
            return self.kits.on_script(c, data)
        if what == "kit_loading" or (what == "state" and c.state in (State.STARTING, State.RESTARTING)):
            self.kits.loading(c)
            if what == "kit_loading":
                return
        if what == "state" and c.state == State.RUNNING and sid in self._kits_reload:
            self._kits_reload.discard(sid)
            c.send("reload")
        if what == "state" and c.state == State.RUNNING:
            self.kits.started(c)
        if sid in self._checks:
            self._check_watch(c, what, data)
        if what == "state" and c.state == State.STOPPED and sid in self._play_backup:
            self._play_backup.discard(sid)
            GLib.idle_add(self._play_backed_up, c)
        elif what == "state" and c.state in (State.STARTING, State.RESTARTING):
            self._play_backup.discard(sid)
        ev = {"ev": "server", "id": sid, "what": what}
        if what == "log":
            ev["data"] = list(data)
        elif what == "progress":
            ev["data"] = list(data)
            ev["label"] = c.busy_label
        elif what == "joined":
            ev["data"] = data
            self.scheduler.on_join(c, data)
        if what in ("state", "players", "info"):
            ev["status"] = self.status(c)
        if what == "info":
            ev["props"] = self.props_snapshot(c)
            self._sync_soon()
        self.emit(ev)

    def visible(self, session):
        """The servers this session may see."""
        return [c for sid, c in self.ctrls.items() if session.can("view", sid)]

    # ---- timers ----------------------------------------------------------------
    def _schedule_tick(self):
        """Every 250 ms: send messages that are due and move restart countdowns along."""
        self.scheduler.tick(list(self.ctrls.values()))
        return True

    def _tick(self):
        """Every second: the computer's memory and each server's restart countdown."""
        self.emit({"ev": "tick", "mem": list(core.system_memory()),
                   "net": list(self.net[-1]) if self.net else None,
                   "sched": {sid: self.sched(c) for sid, c in self.ctrls.items()}})
        return True

    def _sample_stats(self):
        """Every few seconds: each server's CPU, memory and network use, and the computer's network
        use, for the graphs."""
        now = time.monotonic()
        total = netinfo.computer_traffic()
        rate = self._net_rate.update(now, *total) if total else None
        if rate:
            self.net.append((now, rate[0], rate[1], total[0], total[1]))
        ports = {}
        for c in self.ctrls.values():
            if c.is_java and c.proc is not None and str(c.port()).isdigit():
                ports[int(c.port())] = c
        counts = self._tcp.sample(ports) if ports else {}
        for sid, c in self.ctrls.items():
            s = c.sample_stats(self._server_net(sid, c, now, counts))
            if s:
                self.emit({"ev": "stats", "id": sid, "sample": list(s)})
        return True

    def _server_net(self, sid, c, now, counts):
        """A Java server's network use: (received/s, sent/s, received, sent since it started), the
        rates None until there are two readings. None for Bedrock (UDP isn't counted per server)
        and when the server isn't running. counts: {port: (received, sent)} from TcpCounter."""
        proc = c.proc
        port = c.port()
        if not c.is_java or proc is None or not str(port).isdigit():
            self._srv_rate.pop(sid, None)
            self._srv_base.pop(sid, None)
            return None
        received, sent = counts.get(int(port), (0, 0))
        base = self._srv_base.get(sid)
        if not base or base[0] != proc.pid:
            base = self._srv_base[sid] = (proc.pid, received, sent)
            self._srv_rate[sid] = netinfo.Rate()
        r = self._srv_rate[sid].update(now, received, sent) or (None, None)
        return (r[0], r[1], received - base[1], sent - base[2])

    def _watch_props(self):
        """Every 2 seconds: notice server.properties changed by the server or by hand."""
        for sid, c in self.ctrls.items():
            path = os.path.join(c.directory, "server.properties")
            try:
                mt = os.path.getmtime(path)
            except OSError:
                mt = None
            if mt != self._props_mtime.get(sid):
                self._props_mtime[sid] = mt
                c._refresh_max_players()
                self.emit({"ev": "server", "id": sid, "what": "props", "props": self.props_snapshot(c),
                           "status": self.status(c)})
        return True

    def _play_start(self, c):
        """Play time has begun: start the server."""
        c.start()

    def _play_stop(self, c, backup):
        """Play time is over: stop the server, then back it up if wanted (as for restarts)."""
        b = S.plan(c.cfg)["backup"]
        if backup and (b.get("world") or b.get("config")):
            self._play_backup.add(c.cfg["id"])
        c.stop()

    def _play_backed_up(self, c):
        """The server play time stopped is stopped now: make its backup."""
        b = S.plan(c.cfg)["backup"]

        def done(ok, res):
            """The backup finished (or failed)."""
            if not ok:
                self.emit({"ev": "notice", "id": c.cfg["id"],
                           "text": f"{c.cfg['name']}: the backup at the end of play time failed ({res})."})
        if not c.run_busy("Backing up at the end of play time",
                          lambda progress: S.make_backup(c, b.get("world"), b.get("config"), True, progress), done):
            c.info("The backup at the end of play time couldn't be made: the server was busy.")
        return False

    def _scheduled_restart(self, c):
        """A restart countdown has run out: stop, back up if wanted, start again."""
        b = S.plan(c.cfg)["backup"]
        world, conf = b.get("world"), b.get("config")
        c.info("Restarting now, as scheduled.")
        if not (world or conf):
            c.restart()
            return

        def between(start):
            """Called by c.restart after the server stopped: back up, then start()."""
            def done(ok, res):
                """The backup finished (or failed): start the server either way."""
                if not ok:
                    c.info("The backup didn't work, so the server is starting again without a new backup.")
                    self.emit({"ev": "notice", "id": c.cfg["id"],
                               "text": f"{c.cfg['name']}: backup failed ({res}). The server started anyway."})
                start()
            if not c.run_busy("Backing up before starting again",
                              lambda progress: S.make_backup(c, world, conf, True, progress), done):
                start()
        c.restart(between=between)

    def stop_all(self):
        """Ask every running server to stop (when the service is told to shut down)."""
        for c in self.ctrls.values():
            c._restart_pending = False
            c.stop()

    def all_stopped(self):
        """True when no server process is running and no job is busy."""
        return all(c.proc is None and c.state != State.BUSY for c in self.ctrls.values())

    # ---- running actions -----------------------------------------------------------
    def call(self, session, name, params, reply, progress):
        """Run an action for a session. reply(ok, value) is called once with the answer (right
        away, or when a job finishes); progress(done, total, text) reports a job's progress."""
        a = ACTIONS.get(name)
        if a is None:
            return reply(False, f"Unknown action “{name}”.")
        if not isinstance(params, dict):
            return reply(False, "Bad parameters.")
        if session.user is not None and not self._refresh(session):
            return reply(False, "You've been signed out. Sign in again.")
        if self.audit is not None and name not in NO_AUDIT and not (
                not callable(a.perm) and a.perm in QUIET_PERMS):
            reply = self._audited(session, name, params, reply)
        c = None
        sid = None
        if a.server:
            sid = params.get("server")
            c = self.ctrls.get(sid) if isinstance(sid, str) else None
            if c is None or not session.can("view", sid):
                return reply(False, "That server doesn't exist.")
        ctx = Ctx(session, reply, progress)
        self._by = session.id
        try:
            perm = a.perm(params) if callable(a.perm) else a.perm
            if not session.can(perm, sid):
                raise ActionError("You don't have permission to do that.")
            res = a.fn(self, c, params, ctx)
            if not a.job:
                ctx.done(res)
        except (ActionError, U.UserError) as e:
            ctx.fail(e)
        except Exception as e:  # noqa: BLE001 - a bug must not stop the service
            traceback.print_exc()
            # the details (which can name files on this computer) only go to the desktop app
            ctx.fail(f"Something went wrong: {e}" if session.can(LOCAL)
                     else "Something went wrong. The service's log has the details.")
        finally:
            self._by = None
            self._sync_soon()

    def _refresh(self, session):
        """Bring a portal user's session up to date with the user list; False if they may no
        longer use it (removed, turned off, or their password or authenticator changed)."""
        rec = self.users.get(session.user) if self.users else None
        if session.revoked or rec is None or rec.get("disabled") or rec["epoch"] != session.epoch:
            session.revoked = True
            return False
        if rec["rev"] != session.rev:
            session.set_grants(rec["perms"], rec["servers"], rec["commands"])
            session.rev = rec["rev"]
        return True

    def _audited(self, session, name, params, reply):
        """reply, also writing the outcome to the activity log."""
        def logged(ok, value):
            """Log, then answer."""
            self.audit.add(session.name, name, params.get("server"),
                           {k: v for k, v in params.items() if k != "server"}, ok,
                           None if ok else value, getattr(session, "ip", None))
            reply(ok, value)
        return logged

    def _job(self, ctx, fn, then=None):
        """Run fn(progress) in a worker thread and answer the call with its result.

        then(result), if given, runs on the main loop first (to change settings, which must only
        happen there) and its return value is the answer.
        """
        def progress(done, total):
            """Called by fn from the worker thread."""
            ctx.progress(done, total)

        def ok(res):
            """Back on the main loop: finish up and answer."""
            try:
                ctx.done(then(res) if then else res)
            except ActionError as e:
                ctx.fail(e)

        def failed(e):
            """The work failed: say why (the details of an unexpected error only to the desktop)."""
            if isinstance(e, (ActionError, U.UserError, RuntimeError, OSError)) or ctx.session.can(LOCAL):
                ctx.fail(e)
            else:
                print(f"A job failed: {e!r}", flush=True)
                ctx.fail("Something went wrong. The service's log has the details.")
        core.run_async(lambda: fn(progress), ok, failed)

    # ---- whole app ---------------------------------------------------------------
    @action("hello", "view", server=False)
    def _hello(self, _c, _p, ctx):
        """Everything a new window needs: the servers it may see, templates and its permissions."""
        local = ctx.session.can(LOCAL)
        return {"servers": [snapshot_for(ctx.session, self.snapshot(c)) for c in self.visible(ctx.session)],
                "templates": self.cfg.data["templates"],
                "perms": sorted(ctx.session.perms), "user": ctx.session.name,
                "servers_dir": core.DEFAULT_SERVERS_DIR if local else None, "system": SYSTEM,
                "spool": SPOOL if local else None, "consts": CONSTS, "version": version.VERSION,
                "net": [list(x) for x in self.net]}

    @action("net.public_ip", "view", server=False, job=True)
    def _public_ip(self, _c, p, ctx):
        """This network's public (internet) address, looked up on api.ipify.org only when asked,
        and remembered for a while so it isn't asked again and again."""
        if self._public and time.monotonic() - self._public[0] < PUBLIC_IP_KEEP and not _bool(p, "again", False):
            return {"ip": self._public[1]}

        def look_up(_p):
            """Ask api.ipify.org (in the worker thread)."""
            try:
                return netinfo.public_ip()
            except OSError as e:
                raise ActionError(f"Could not find the public address: {e}")

        def got(ip):
            """Remember it."""
            self._public = (time.monotonic(), ip)
            return {"ip": ip}
        self._job(ctx, look_up, got)

    @action("versions.java", "create", server=False, job=True)
    def _versions_java(self, _c, _p, ctx):
        """The Java Edition releases, newest first."""
        def got(res):
            """Remember the links (set-up names a version, never a link) and answer."""
            latest, rel = res
            self._java_versions = dict(rel)
            return {"latest": latest, "versions": [v for v, _ in rel]}
        self._job(ctx, lambda _p: core.java_releases(), got)

    @action("versions.bedrock", "create", server=False, job=True)
    def _versions_bedrock(self, _c, _p, ctx):
        """The Bedrock release and preview versions."""
        def got(links):
            """Remember the links and answer with the versions."""
            self._bedrock_links = links
            return {ch: core.bedrock_version_from_url(u) for ch, u in links.items()}
        self._job(ctx, lambda _p: core.bedrock_links(), got)

    @action("server.create", "create", server=False, job=True)
    def _create(self, _c, p, ctx):
        """Set up a new server: download it (or add an existing folder) and add it to the list.

        Only the desktop owner may choose the folder or add an existing one; servers set up from
        the portal always go in the servers folder.
        """
        name = _str(p, "name", 80).strip()
        kind = _choice(p, "type", ("java", "bedrock"))
        mem = _int(p, "mem_max", 512, 131072, 2048)
        if not _bool(p, "eula", False):
            raise ActionError("You need to agree to the Minecraft EULA to run a server.")
        existing = _bool(p, "existing", False)
        folder = p.get("dir")
        if (existing or folder) and not ctx.session.can(LOCAL):
            raise ActionError("Only the desktop app can choose the folder.")
        if any(s["name"] == name for s in self.cfg.servers):
            raise ActionError("A server with that name already exists.")
        if folder:
            d = os.path.abspath(os.path.expanduser(_str(p, "dir", 4096)))
            check_folder(d, "server folder")
        else:
            slug = re.sub(r"[^A-Za-z0-9_-]+", "-", name).strip("-") or "server"
            d = os.path.join(core.DEFAULT_SERVERS_DIR, slug)
        if any(os.path.realpath(s["dir"]) == os.path.realpath(d) for s in self.cfg.servers):
            raise ActionError("Another server already uses that folder.")
        marker = "server.jar" if kind == "java" else "bedrock_server"
        if existing:
            if not os.path.isfile(os.path.join(d, marker)):
                raise ActionError(f"No {marker} found in {d}.")
        elif os.path.isdir(d) and os.listdir(d):
            raise ActionError("That folder is not empty. Choose another folder or use the existing server files.")
        cfg = core.new_server_cfg(uuidlib.uuid4().hex, name, kind, d, mem)

        def add(_res=None):
            """Back on the main loop: add the server to the list and tell everyone."""
            self.cfg.servers.append(cfg)
            self.save()
            c = self._make_ctrl(cfg)
            if ctx.session.servers is not None:      # a user limited to some servers: add this one
                ctx.session.servers.add(cfg["id"])
                if ctx.session.user and self.users:
                    self.users.add_server(ctx.session.user, cfg["id"])
            c.info(f"Server '{name}' added in {d}. Press Start to run it.")
            self.emit({"ev": "servers", "added": self.snapshot(c)})
            return {"id": cfg["id"]}

        if existing:
            if kind == "java":
                core.write_eula(d)
            cfg["version"] = "existing"
            return ctx.done(add())
        if kind == "java":
            vid = _str(p, "version", 40)
            url = self._java_versions.get(vid)
            if not url:
                raise ActionError("Unknown version. Load the version list again.")
            job = lambda progress: core.install_java(cfg, vid, url, progress, eula=True)  # noqa: E731
        else:
            ch = _choice(p, "channel", ("release", "preview"))
            if ch == "preview":
                cfg["channel"] = "preview"      # its updates stay on the preview versions
            url = self._bedrock_links.get(ch)
            if not url:
                raise ActionError("Unknown version. Load the version list again.")
            job = lambda progress: core.install_bedrock(cfg, url, progress)  # noqa: E731
        self._job(ctx, job, add)

    @action("server.remove", "remove")
    def _remove(self, c, _p, _ctx):
        """Remove a stopped server from the list (its files are kept)."""
        if c.is_active() or c.state == State.BUSY:
            raise ActionError("Stop the server first.")
        sid = c.cfg["id"]
        self.cfg.servers[:] = [s for s in self.cfg.servers if s["id"] != sid]
        self.ctrls.pop(sid, None)
        self._sent.pop(sid, None)
        self.save()
        self.emit({"ev": "servers", "removed": sid})
        return True

    @action("templates.set", "templates", server=False)
    def _templates_set(self, _c, p, _ctx):
        """Replace the message templates (the whole list, checked)."""
        ts = p.get("templates")
        if not isinstance(ts, list) or len(ts) > 500:
            raise ActionError("Templates must be a list.")
        clean = [_clean_template(t) for t in ts]
        if len({t["id"] for t in clean}) != len(clean):
            raise ActionError("Two templates have the same id.")
        self.cfg.data["templates"][:] = clean
        self.save()
        return True

    # ---- one server: power and console --------------------------------------------
    def _may_start(self, c, ctx):
        """Outside a server's play time (when play time stops it), only the desktop app may start
        it, and it then runs until the end of the next play time."""
        if c.proc is not None or not self.scheduler.play_closed(c):
            return
        if not ctx.session.can(LOCAL):
            p = S.plan(c.cfg)["playtime"]
            _open, start, _end = PT.state(p, time.time())
            raise ActionError("It's outside play time, so the server can't be started now. "
                              f"Play time starts {PT.say_when(start, time.time())}.")
        end = self.scheduler.started_by_hand(c)
        c.info(f"Started outside play time: the server stops {PT.say_when(end, time.time())}, "
               "at the end of the next play time." if end else "Started outside play time.")

    @action("server.start", "power")
    def _start(self, c, _p, ctx):
        """Start the server. Returns False if it can't (the reason is in its console). Outside
        play time only the desktop app may start it."""
        self._may_start(c, ctx)
        return c.start()

    @action("server.stop", "power")
    def _stop(self, c, _p, _ctx):
        """Ask the server to save and stop."""
        c.stop()
        return True

    @action("server.restart", "power")
    def _restart(self, c, _p, ctx):
        """Stop and start the server again (start it, if it's stopped)."""
        self._may_start(c, ctx)
        c.restart()
        return True

    @action("server.kill", "kill")
    def _kill(self, c, _p, _ctx):
        """Kill a server that doesn't respond."""
        c.kill()
        return True

    @action("server.send", "command")
    def _send(self, c, p, ctx):
        """Send a console command. "stop" goes through server.stop, so it counts as a stop on
        purpose (not a crash to restart from) and needs the "power" permission."""
        cmd = " ".join(_str(p, "command", 32000).splitlines()).strip()
        if not ctx.session.may_send(cmd):
            raise ActionError("You may not send that command.")
        words = cmd.lstrip("/").split()
        if words and words[0].lower() == "stop":
            if not ctx.session.can("power", c.cfg["id"]):
                raise ActionError("You don't have permission to stop the server.")
            c.stop()
            return True
        return c.send(cmd)

    @action("server.note", LOCAL)
    def _note(self, c, p, _ctx):
        """Write a line in the server's console as the app (tag colours it)."""
        text = _str(p, "text", 4000, allow_empty=True)
        tag = p.get("tag", "sys")
        if tag not in (None, "sys", "warn", "error", "cmd"):
            raise ActionError("Bad tag.")
        if p.get("raw"):
            c.log(text, tag)
        else:
            c.info(text)
        return True

    # ---- one server: settings ------------------------------------------------------
    @action("server.cfg.set", lambda p: CFG_KEYS.get(p.get("key"), ("settings",))[0])
    def _cfg_set(self, c, p, _ctx):
        """Change one of the app's options for the server (see CFG_KEYS)."""
        key = p.get("key")
        if key not in CFG_KEYS:
            raise ActionError("That option can't be changed.")
        value = CFG_KEYS[key][1](p)
        if key == "backup_dir":
            check_folder(value, "backup folder")
        if key == "backup_dir" and value and not os.access(value, os.W_OK):
            raise ActionError("That folder can't be written to.")
        c.cfg[key] = value
        self.save()
        return True

    @action("server.props.get", "view")
    def _props_get(self, c, _p, ctx):
        """The server's server.properties."""
        return props_for(ctx.session, self.props_snapshot(c))

    @action("server.props.save",
            lambda p: "packs" if set(p.get("changes") or {}) <= PACK_PROP_KEYS and p.get("changes") else "settings")
    def _props_save(self, c, p, ctx):
        """Write changed settings to server.properties; restart=True also restarts the server."""
        changes = p.get("changes")
        if not isinstance(changes, dict) or not changes or len(changes) > 500:
            raise ActionError("Nothing to save.")
        for k, v in changes.items():
            if not isinstance(k, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", k) \
                    or not isinstance(v, str) or len(v) > 32000:
                raise ActionError(f"Bad setting: {k!r}.")
            if local_prop(k) and not ctx.session.can(LOCAL):
                raise ActionError(f"“{k}” can only be changed in the desktop app (it opens another way "
                                  "to send console commands).")
            if k == "level-name" and not core.safe_level_name(v):
                raise ActionError("The world name (level-name) must be a plain folder name: no / or \\, "
                                  "not . or .., and no spaces at the start or end.")
        restart = _bool(p, "restart", False)
        if restart and not ctx.session.can("power", c.cfg["id"]):
            raise ActionError("You don't have permission to restart the server.")
        try:
            c.props.save(changes)
        except OSError as e:
            raise ActionError(f"Could not save: {e}")
        c._refresh_max_players()
        c.info(f"Saved {len(changes)} setting(s) to server.properties: " + ", ".join(changes))
        snap = self.props_snapshot(c)
        self._props_mtime[c.cfg["id"]] = snap["mtime"]
        self.emit({"ev": "server", "id": c.cfg["id"], "what": "props", "props": snap, "status": self.status(c)})
        if restart:
            c.restart()
        return props_for(ctx.session, snap)

    @action("server.update_check", "update", job=True)
    def _update_check(self, c, _p, ctx):
        """Is a newer official server out? With what might not work after updating: the packs
        in use and the kits (see core.check_update for the rest)."""
        def then(info):
            """Add what's in use (on the main loop, which owns the settings)."""
            return dict(info, packs=self._packs_in_use(c), kits=len(c.cfg.get("kits") or []),
                        state=c.state, players=len(c.players))
        self._job(ctx, lambda _p: c.check_update(), then)

    def _packs_in_use(self, c, warnings=False):
        """The packs the server uses: [name], or with warnings=True [[name, why it may not work
        on this version]] for those made for another version."""
        out = []
        try:
            if c.is_java:
                for d in c.packs.list_datapacks():
                    if d["enabled"] and not d["managed"]:
                        out.append([d["name"], d["warning"]])
                rp = c.cfg.get("rp_active")
                if rp:
                    path = os.path.join(c.directory, "resourcepacks", rp)
                    out.append([rp, c.packs.rp_warning(path) if os.path.exists(path) else None])
            else:
                for rec in c.cfg.get("bedrock_packs", []):
                    if rec.get("enabled", True):
                        out.append([rec["name"], c.packs.bedrock_rec_warning(rec)])
        except (OSError, ValueError, packs.PackError):
            pass
        return [x for x in out if x[1]] if warnings else [x[0] for x in out]

    @action("server.update", "update", job=True)
    def _update(self, c, p, ctx):
        """Download and install the newest official server software (the server must be stopped).
        version: the version the user agreed to (nothing is installed if a newer one came out).
        Worlds and settings stay. Afterwards the kits are written for the new version, and the
        answer says which packs were made for another version (they're turned off at the next
        start, unless the user turns them on again)."""
        if c.state != State.STOPPED:
            raise ActionError("Stop the server before updating it.")
        expect = p.get("version")
        if expect is not None and not (isinstance(expect, str) and 0 < len(expect) <= 40):
            raise ActionError("Bad version.")
        before = c.installed_version()

        def done(ok, res):
            """Back on the main loop: bring the kits and packs up to date, and answer."""
            if not ok:
                return ctx.fail(res)
            updated = c.installed_version() != before
            if updated:
                # packs turned on anyway were turned on for the old version: check them again
                c.cfg.pop("packs_forced", None)
                try:
                    c.write_kits()
                except (OSError, ValueError, K.KitError) as e:
                    c.info(f"Kits could not be written for the new version: {e}")
                c._save_cfg()
                self._sync_soon()
            ctx.done({"message": str(res), "updated": updated, "version": c.installed_version(),
                      "packs_off": self._packs_in_use(c, warnings=True) if updated else [],
                      "kits": len(c.cfg.get("kits") or []),
                      "java_required": c.required_java() if c.is_java else None})
        if not c.run_busy("Updating server", lambda progress: c.update_software(progress, expect), done):
            raise ActionError("The server is busy.")

    @action("server.check_start", "power", job=True)
    def _check_start(self, c, _p, ctx):
        """Start the server and watch it start (after an update): the answer, once it's running
        or has stopped, has the warnings and errors it printed meanwhile, so they can be
        checked. It stays running."""
        if c.proc is not None or c.state != State.STOPPED:
            raise ActionError("The server isn't stopped.")
        self._may_start(c, ctx)
        sid = c.cfg["id"]
        rec = {"ctx": ctx, "t": time.monotonic(), "lines": [], "log": len(c.log_lines)}
        self._checks[sid] = rec
        if not c.start():
            self._checks.pop(sid, None)
            reason = next((t for t, _tag in reversed(c.log_lines) if "Cannot start" in t or "Failed to start" in t),
                          "The server couldn't start: see its console.")
            return ctx.done({"ok": False, "seconds": 0, "reason": reason, "lines": []})
        GLib.timeout_add_seconds(CHECK_START_LIMIT, lambda: self._check_done(c, None) and False)

    def _check_watch(self, c, what, data):
        """A check start is running: note its warnings and errors, and finish once the server is
        running (ok) or has stopped (it couldn't start)."""
        rec = self._checks.get(c.cfg["id"])
        if not rec:
            return
        if what == "log" and data[1] in ("warn", "error") and len(rec["lines"]) < CHECK_START_LINES:
            rec["lines"].append(list(data))
        elif what == "state" and c.state == State.RUNNING:
            self._check_done(c, True)
        elif what == "state" and c.state in (State.STOPPED, State.RESTARTING) and c.proc is None:
            self._check_done(c, False)

    def _check_done(self, c, ok):
        """Answer the check start (ok None: it took too long)."""
        rec = self._checks.pop(c.cfg["id"], None)
        if not rec:
            return
        out = {"ok": bool(ok), "seconds": round(time.monotonic() - rec["t"]), "lines": rec["lines"],
               "kits": len(c.cfg.get("kits") or [])}
        if not c.is_java and out["kits"]:
            out["kits_ready"] = self.kits.ready(c)
        if ok is None:
            out["reason"] = (f"The server hadn't finished starting after {CHECK_START_LIMIT // 60} minutes. "
                             "It's still starting: watch its console.")
        elif not ok:
            out["reason"] = "The server stopped while starting. The lines below, and its console, say why."
        rec["ctx"].done(out)
        return True

    @action("server.world_size", "view", job=True)
    def _world_size(self, c, _p, ctx):
        """The size of the server's active world folder."""
        world = c.world_dir()
        local = ctx.session.can(LOCAL)
        self._job(ctx, lambda _p: {"exists": os.path.isdir(world), "size": core.folder_size(world),
                                   "path": world if local else None, "name": os.path.basename(world)})

    @action("server.addresses", "view")
    def _addresses(self, c, _p, _ctx):
        """The addresses and ports players connect to (see netinfo.addresses)."""
        return netinfo.addresses(c.cfg["type"], c.props.values)

    @action("server.snapshot", "view")
    def _snapshot(self, c, _p, ctx):
        """Everything about the server (as in hello), for a window that needs to catch up."""
        return snapshot_for(ctx.session, self.snapshot(c))

    @action("server.java", "view", job=True)
    def _java(self, c, p, ctx):
        """The Java program the server would use, its version, and the version it needs.
        recheck=True looks again (after Java was installed)."""
        if p.get("recheck") is True:
            core.clear_java_cache()
        req = c.required_java()
        local = ctx.session.can(LOCAL)

        def find(_p):
            """In the background: the Java program (only its name for portal users)."""
            exe, major = c.java()
            return {"exe": exe if local or not exe else os.path.basename(exe), "major": major, "required": req}
        self._job(ctx, find)

    @action("server.completion", "view", job=True)
    def _completion(self, c, _p, ctx):
        """The command list for auto-complete: {"tree", "lists"} from the server itself, or
        {"fallback": True} (use the app's own list) while a Java server's list is being made, after
        which a "completion" event says it's ready."""
        cfg = c.cfg
        if cfg["type"] == "bedrock":
            return self._job(ctx, lambda _p: _commands_json(completion.bedrock_commands(cfg["dir"])))
        jar = os.path.join(cfg["dir"], "server.jar")
        if not os.path.isfile(jar):
            return ctx.done({"fallback": True})
        cmds = completion.load_java_cache(cfg.get("version"), jar)
        if cmds:
            return ctx.done(_commands_json(cmds))
        key = completion.java_cache_path(cfg.get("version"), jar)
        if key not in self._completion_running:
            self._completion_running.add(key)
            sid = cfg["id"]

            def made(_out):
                """The list is ready (or failed): tell windows to ask again."""
                self._completion_running.discard(key)
                if _out:
                    self.emit({"ev": "server", "id": sid, "what": "completion"})

            def make():
                """Find Java and run the server's data generator."""
                java = c.java()[0]
                return completion.generate_java(jar, cfg.get("version"), java) if java else None
            core.run_async(make, made, lambda _e: self._completion_running.discard(key))
        ctx.done({"fallback": True})

    # ---- one server: packs ---------------------------------------------------------
    @action("packs.list", "view")
    def _packs_list(self, c, _p, ctx):
        """Everything the Packs tab shows (portal users get no folder paths)."""
        pm = c.packs
        if c.is_java:
            out = {"datapack_dir": pm.datapack_dir(), "disabled_dir": pm.disabled_dir(),
                   "rp_dir": pm.rp_dir(), "datapacks": [d for d in pm.list_datapacks() if not d["managed"]],
                   "rps": pm.list_java_rps(),
                   "host_port": pm.host_port(), "host_address": pm.host_address(), "lan_ip": packs.lan_ip()}
        else:
            out = {"behavior": pm.list_bedrock(packs.BEHAVIOR), "resource": pm.list_bedrock(packs.RESOURCE),
                   "behavior_dir": pm.pack_dir(packs.BEHAVIOR), "resource_dir": pm.pack_dir(packs.RESOURCE)}
        if not ctx.session.can(LOCAL):
            out = {k: v for k, v in out.items() if not k.endswith("_dir")}
            for k in ("datapacks", "rps", "behavior", "resource"):
                if k in out:
                    out[k] = [{f: v for f, v in item.items() if f != "path"} for item in out[k]]
        return out

    def _busy_guard(self, c):
        """Refuse pack changes while a job is busy."""
        if c.state == State.BUSY:
            raise ActionError("Wait for the current task to finish.")

    def _datapacks_changed(self, c, msg):
        """Log a data pack change and apply it: /reload if the server runs. Returns how it applies:
        "reloaded", "later" (starting up: run reload once it's up) or "start" (at the next start)."""
        c.info(msg + ".")
        if c.state == State.RUNNING:
            c.send("reload")
            return "reloaded"
        return "later" if c.is_active() else "start"

    def _datapack(self, c, name):
        """The data pack called name (on or off), or ActionError."""
        for d in c.packs.list_datapacks():
            if d["name"] == name and not d["managed"]:
                return d
        raise ActionError("That data pack isn't there any more.")

    @action("packs.datapack.set", "packs")
    def _datapack_set(self, c, p, _ctx):
        """Turn a Java data pack on or off."""
        self._busy_guard(c)
        item = self._datapack(c, _str(p, "name", 300))
        on = _bool(p, "on")
        try:
            c.packs.set_datapack_enabled(item, on, by_user=True)
        except OSError as e:
            raise ActionError(f"Could not move the pack: {e}")
        self.save()
        note = " anyway (it's made for another Minecraft version)" if on and item.get("warning") else ""
        return self._datapacks_changed(c, f"Data pack {item['name']} turned {'on' if on else 'off'}{note}")

    @action("packs.datapack.remove", "packs")
    def _datapack_remove(self, c, p, _ctx):
        """Move a Java data pack to the trash."""
        self._busy_guard(c)
        item = self._datapack(c, _str(p, "name", 300))
        try:
            packs.remove_path(item["path"])
        except OSError as e:
            raise ActionError(f"Could not remove the pack: {e}")
        c.packs.set_forced("data/" + item["name"], False)
        self.save()
        if item["enabled"]:
            return self._datapacks_changed(c, f"Data pack {item['name']} removed")
        c.info(f"Data pack {item['name']} removed.")
        return "none"

    @action("packs.remove_many", "packs")
    def _packs_remove_many(self, c, p, _ctx):
        """Remove several packs at once (to the trash): kind "datapack" or "rp" with names, or
        "bedrock" with uuids. Data packs are reloaded once at the end. Returns {"removed": [names],
        "problems": [text], "applies": how a data pack change applies, or None}."""
        self._busy_guard(c)
        kind = _choice(p, "kind", ("datapack", "rp", "bedrock"))
        ids = p.get("names") if kind != "bedrock" else p.get("uuids")
        if not isinstance(ids, list) or not ids or len(ids) > 1000 or not all(isinstance(x, str) for x in ids):
            raise ActionError("Choose the packs to remove.")
        removed, problems, any_on = [], [], False
        if kind == "datapack":
            items = {d["name"]: d for d in c.packs.list_datapacks() if not d["managed"]}
            for n in dict.fromkeys(ids):
                item = items.get(n)
                if item is None:
                    problems.append(f"{n}: isn't there any more.")
                    continue
                try:
                    packs.remove_path(item["path"])
                except OSError as e:
                    problems.append(f"{n}: couldn't be removed ({e}).")
                    continue
                c.packs.set_forced("data/" + n, False)
                removed.append(n)
                any_on = any_on or item["enabled"]
        elif kind == "rp":
            items = {r["name"]: r for r in c.packs.list_java_rps()}
            for n in dict.fromkeys(ids):
                item = items.get(n)
                if item is None:
                    problems.append(f"{n}: isn't there any more.")
                    continue
                try:
                    packs.remove_path(item["path"])
                except OSError as e:
                    problems.append(f"{n}: couldn't be removed ({e}).")
                    continue
                if item["active"]:
                    c.cfg["rp_active"] = ""
                removed.append(n)
        else:
            recs = {r["uuid"]: r for r in c.packs.bedrock_packs()}
            for u in dict.fromkeys(ids):
                rec = recs.get(u)
                if rec is None:
                    problems.append("A pack isn't there any more.")
                    continue
                try:
                    c.packs.remove_bedrock(u)
                except (OSError, packs.PackError) as e:
                    problems.append(f"{rec['name']}: couldn't be removed ({e}).")
                    continue
                removed.append(rec["name"])
        self.save()
        what = {"datapack": "data pack", "rp": "resource pack", "bedrock": "pack"}[kind]
        msg = f"Removed {len(removed)} {what}{'' if len(removed) == 1 else 's'}"
        applies = None
        if kind == "datapack" and any_on:
            applies = self._datapacks_changed(c, msg + ": " + ", ".join(removed))
        elif removed:
            c.info(msg + ": " + ", ".join(removed) + ".")
        return {"removed": removed, "problems": problems, "applies": applies}

    @action("packs.rp.active", "packs")
    def _rp_active(self, c, p, _ctx):
        """Choose the resource pack sent to Java players ("" = none)."""
        name = _str(p, "name", 300, allow_empty=True)
        if name and name not in {r["name"] for r in c.packs.list_java_rps()}:
            raise ActionError("That resource pack isn't there any more.")
        c.cfg["rp_active"] = name
        c.info(f"Resource pack for players: {name or 'none'}.")
        self.save()
        return True

    @action("packs.rp.remove", "packs")
    def _rp_remove(self, c, p, _ctx):
        """Move a Java resource pack to the trash (and stop sending it if it was chosen)."""
        self._busy_guard(c)
        name = _str(p, "name", 300)
        item = next((r for r in c.packs.list_java_rps() if r["name"] == name), None)
        if not item:
            raise ActionError("That resource pack isn't there any more.")
        try:
            packs.remove_path(item["path"])
        except OSError as e:
            raise ActionError(f"Could not remove the pack: {e}")
        if item["active"]:
            c.cfg["rp_active"] = ""
        c.info(f"Resource pack {name} removed.")
        self.save()
        return True

    def _bedrock_op(self, c, fn, msg):
        """Change the world's Bedrock pack lists, then save and report."""
        self._busy_guard(c)
        try:
            fn()
        except (OSError, packs.PackError) as e:
            self.save()
            raise ActionError(f"Could not update the world's pack list: {e}")
        c.info(msg + ".")
        self.save()
        return True

    def _bedrock_item(self, c, uuid):
        """A Bedrock pack record by uuid, or ActionError."""
        if not isinstance(uuid, str):
            raise ActionError("Bad pack id.")
        for kind in (packs.BEHAVIOR, packs.RESOURCE):
            for rec in c.packs.list_bedrock(kind):
                if rec["uuid"] == uuid:
                    return rec
        raise ActionError("That pack isn't there any more.")

    @action("packs.bedrock.set", "packs")
    def _bedrock_set(self, c, p, _ctx):
        """Turn a Bedrock pack on or off in the active world."""
        rec = self._bedrock_item(c, p.get("uuid"))
        on = _bool(p, "on")
        return self._bedrock_op(c, lambda: c.packs.set_bedrock_enabled(rec["uuid"], on),
                                f"{rec['name']} turned {'on' if on else 'off'}")

    @action("packs.bedrock.remove", "packs")
    def _bedrock_remove(self, c, p, _ctx):
        """Remove a Bedrock pack from the world and move its files to the trash."""
        rec = self._bedrock_item(c, p.get("uuid"))
        return self._bedrock_op(c, lambda: c.packs.remove_bedrock(rec["uuid"]), f"{rec['name']} removed")

    @action("packs.import", "packs", job=True)
    def _packs_import(self, c, p, ctx):
        """Add pack files or folders. The desktop app gives paths on this computer; the portal
        gives the files it received (each in a folder of the incoming folder named for the
        signed-in session, so nobody can import someone else's upload or any other file)."""
        self._busy_guard(c)
        paths = p.get("paths")
        if not isinstance(paths, list) or not paths or not all(isinstance(x, str) for x in paths):
            raise ActionError("No files given.")
        drop = None
        if not ctx.session.can(LOCAL):
            if not SYSTEM:
                raise ActionError("Adding packs from the portal needs remote access to be set up.")
            prefix = upload_prefix(ctx.session)
            real_spool = os.path.realpath(SPOOL)
            for x in paths:
                rel = os.path.relpath(os.path.realpath(x), real_spool)
                if rel.startswith("..") or not rel.split(os.sep)[0].startswith(prefix) or os.sep not in rel:
                    raise ActionError("Files to add must be ones you uploaded.")
        if SYSTEM:
            # the window copies the files into one new folder in the incoming folder first
            if not all(inside(x, SPOOL) and os.path.realpath(x) != os.path.realpath(SPOOL) for x in paths):
                raise ActionError("Files to add must be in the incoming folder.")
            tops = {os.path.relpath(os.path.realpath(x), os.path.realpath(SPOOL)).split(os.sep)[0] for x in paths}
            if len(tops) != 1:
                raise ActionError("Files to add must be in one folder.")
            drop = os.path.join(SPOOL, tops.pop())

        def cleanup():
            """Remove the incoming copies once they're imported (or failed)."""
            if drop:
                shutil.rmtree(drop, ignore_errors=True)

        def finish(res):
            """Back on the main loop: list Bedrock packs in the world, and report."""
            added, problems, records = res
            if records:
                try:
                    c.packs.commit_bedrock(records)
                except (OSError, packs.PackError) as e:
                    problems.append(f"The world's pack list could not be updated: {e}")
            self.save()
            for kind, name in added:
                c.info(f"Added {packs.KIND_LABEL[kind]}: {name}")
            for msg in problems:
                c.info(f"Pack problem: {msg}")
            reloaded = False
            if c.is_java and any(k == packs.DATAPACK for k, _ in added) and c.state == State.RUNNING:
                c.send("reload")
                reloaded = True
            return {"added": [list(a) for a in added], "problems": problems, "bedrock": bool(records),
                    "reloaded": reloaded}

        def work(_p):
            """In the background: import, then clear the incoming copies."""
            try:
                return c.packs.import_paths(paths)
            finally:
                cleanup()
        self._job(ctx, work, finish)

    # ---- one server: backups -------------------------------------------------------
    def _backup(self, c, name):
        """This server's backup with this file name, or ActionError."""
        if not isinstance(name, str):
            raise ActionError("Bad backup name.")
        for b in S.list_backups(c.cfg):
            if b["file"] == name:
                return b
        raise ActionError("That backup isn't there any more.")

    @action("backups.list", "view")
    def _backups_list(self, c, _p, ctx):
        """This server's backups, newest first, and the space on the backup drive."""
        folder = S.backup_dir(c.cfg)
        return {"folder": folder if ctx.session.can(LOCAL) else None, "free": _free(folder),
                "backups": [dict(b, when=b["when"].isoformat(), path=None) for b in S.list_backups(c.cfg)]}

    @action("backups.create", "backup.create", job=True)
    def _backups_create(self, c, p, ctx):
        """Back up the world and/or settings now (the server must be stopped)."""
        world, conf = _bool(p, "world", True), _bool(p, "config", True)
        if not (world or conf):
            raise ActionError("Choose what to back up.")
        if c.state != State.STOPPED:
            raise ActionError("Stop the server before backing up, so the world is fully saved.")
        if not c.run_busy("Backing up world and settings",
                          lambda progress: S.make_backup(c, world, conf, auto=False, progress=progress),
                          lambda ok, res: ctx.done(res) if ok else ctx.fail(res)):
            raise ActionError("The server is busy.")

    @action("backups.delete", "backup.delete")
    def _backups_delete(self, c, p, _ctx):
        """Delete a backup for good."""
        b = self._backup(c, p.get("file"))
        try:
            S.delete_backup(b["path"])
        except OSError as e:
            raise ActionError(f"Could not delete the backup: {e}")
        c.info(f"Deleted the backup {b['file']}.")
        return b["size"]

    @action("backups.inspect", "backup.restore", job=True)
    def _backups_inspect(self, c, p, ctx):
        """Read a backup back in full and say what's in it, plus the disk space for restoring.

        The result is kept, so backups.restore uses this checked result (never one sent back by
        the window)."""
        b = self._backup(c, p.get("file"))
        sid, path, edition = c.cfg["id"], b["path"], c.cfg["type"]
        wd = c.world_dir()
        root, bdir = c.directory, S.backup_dir(c.cfg)

        def work(progress):
            """In the background: check the archive and measure what's there now."""
            scan = S.inspect_backup(path, edition, progress)
            scan["current_world_bytes"] = core.folder_size(wd) if os.path.isdir(wd) else 0
            scan["space"] = {"free_root": _free(root), "free_backup": _free(bdir),
                             "same_device": _device(root) == _device(bdir)}
            scan["world_dir"] = wd
            return scan
        local = ctx.session.can(LOCAL)

        def keep(scan):
            """Remember the checked result for the restore (portal users get no folder path)."""
            self._scans[(sid, b["file"])] = (os.path.getmtime(path), scan)
            return scan if local else dict(scan, world_dir=None)
        self._job(ctx, work, keep)

    @action("backups.restore", "backup.restore", job=True)
    def _backups_restore(self, c, p, ctx):
        """Restore a checked backup (see schedule.restore_backup). A running server is stopped,
        restored and started again; players are told first."""
        b = self._backup(c, p.get("file"))
        world, settings, safety = _bool(p, "world"), _bool(p, "settings"), _bool(p, "safety")
        kept = self._scans.get((c.cfg["id"], b["file"]))
        if not kept or kept[0] != os.path.getmtime(b["path"]):
            raise ActionError("Check the backup first.")
        scan = kept[1]
        if c.state == State.BUSY:
            raise ActionError("Wait for the current task to finish.")
        if c.state not in (State.STOPPED, State.RUNNING):
            raise ActionError("Wait until the server has finished starting or stopping.")
        if c.state == State.RUNNING and not ctx.session.can("power", c.cfg["id"]):
            raise ActionError("The server is running, and you don't have permission to restart it.")
        label = "Restoring backup"

        def job(progress):
            """In the background: the restore itself."""
            return S.restore_backup(c, b["path"], scan, world, settings, safety, progress,
                                    say=lambda text: core.ui(c.info, text))

        def finished(ok, res, start=None):
            """Answer the call, and start the server again if it was running."""
            if start:
                start()
            ctx.done(res) if ok else ctx.fail(res)

        if c.state == State.STOPPED:
            c.run_busy(label, job, finished)
        else:
            self.scheduler.cancel(c, tell_players=False)
            c.send("say The server is restarting to restore a backup. Back in a moment!")

            def between(start):
                """Called once the server has stopped: restore, then start it again."""
                if not c.run_busy(label, job, lambda ok, res: finished(ok, res, start)):
                    start()
                    ctx.fail("The server was busy.")
            c.restart(between=between)

    # ---- one server: schedules -----------------------------------------------------
    @action("schedule.set", lambda p: {"backup": "backup.settings", "playtime": "playtime"}.get(p.get("part"), "schedule"))
    def _schedule_set(self, c, p, _ctx):
        """Replace one part of the server's schedule: "messages", "join", "restart", "backup" or
        "playtime" (which needs its own permission)."""
        part = _choice(p, "part", ("messages", "join", "restart", "backup", "playtime"))
        v = p.get("value")
        plan = S.plan(c.cfg)
        tids = {t["id"] for t in self.cfg.data["templates"]}
        if part == "playtime":
            try:
                new = PT.clean(v, plan["playtime"], tids)
            except PT.PlayTimeError as e:
                raise ActionError(str(e))
            was_on = plan["playtime"]["enabled"]
            plan["playtime"].clear()
            plan["playtime"].update(new)
            if new["enabled"] and not was_on and new["mode"] == "stop":
                # turned on now: a play time going on now doesn't start a stopped server
                is_open, start, _end = PT.state(new, time.time())
                if is_open:
                    c.cfg.setdefault("play_state", {})["opened"] = start
            c.info("Play time " + ("on. " + PT.status_text(new, time.time()) if new["enabled"] else "is off."))
        elif part == "messages":
            if not isinstance(v, list) or len(v) > 200:
                raise ActionError("Messages must be a list.")
            old = {m.get("id"): m for m in plan["messages"]}
            out = []
            for m in v:
                if not isinstance(m, dict):
                    raise ActionError("Bad message.")
                mid = _entry_id(m)
                last = m.get("last")
                prev = old.get(mid, {}).get("last")
                # the service updates "last" as it sends; keep the later of the two
                last = max(x for x in (last, prev, 0) if isinstance(x, (int, float)))
                out.append({"id": mid, "template": m.get("template") if m.get("template") in tids else None,
                            "every": _int(m, "every", 1, 100000, 30),
                            "unit": _choice(m, "unit", [u[0] for u in S.UNITS]) if "unit" in m else "minutes",
                            "enabled": _bool(m, "enabled", True), "only_players": _bool(m, "only_players", True),
                            "last": last or None})
            plan["messages"][:] = out
        elif part == "join":
            if not isinstance(v, list) or len(v) > 100:
                raise ActionError("Join messages must be a list.")
            plan["join"][:] = [{"id": _entry_id(m), "template": m.get("template") if m.get("template") in tids else None,
                                "to": _choice(m, "to", ("player", "everyone")) if "to" in m else "player",
                                "delay": _int(m, "delay", 0, 120, 3), "enabled": _bool(m, "enabled", True),
                                "first_only": _bool(m, "first_only", False)}
                               for m in v if isinstance(m, dict)]
        elif part == "restart":
            if not isinstance(v, dict):
                raise ActionError("Bad restart settings.")
            r = plan["restart"]
            new = dict(r)
            for k in ("enabled", "countdown", "do_restart"):
                if k in v:
                    new[k] = _bool(v, k)
            if "mode" in v:
                new["mode"] = _choice(v, "mode", ("interval", "daily"))
            if "every" in v:
                new["every"] = _int(v, "every", 1, 100000)
            if "unit" in v:
                new["unit"] = _choice(v, "unit", [u[0] for u in S.UNITS])
            if "times" in v:
                if not isinstance(v["times"], list) or not all(isinstance(t, str) for t in v["times"]):
                    raise ActionError("Bad restart times.")
                try:
                    new["times"] = S.parse_times(", ".join(v["times"]))
                except ValueError as e:
                    raise ActionError(f"Bad restart time: {e}")
            if "warn" in v:
                if not isinstance(v["warn"], list) or not all(isinstance(x, int) and 0 < x <= 1440 for x in v["warn"]):
                    raise ActionError("Warnings must be minutes from 1 to 1440.")
                new["warn"] = sorted(set(v["warn"]), reverse=True)
            for k in ("warn_template", "countdown_template"):
                if k in v:
                    new[k] = v[k] if v[k] in tids else None
            if new["mode"] == "interval" and S.every_seconds(new) < 600:
                new["every"], new["unit"] = 10, "minutes"    # same limit as the Schedule tab
            r.update(new)
        else:
            if not isinstance(v, dict):
                raise ActionError("Bad backup settings.")
            plan["backup"].update(world=_bool(v, "world", plan["backup"]["world"]),
                                  config=_bool(v, "config", plan["backup"]["config"]))
        self.save()
        return True

    @action("schedule.send_message", "schedule")
    def _send_message(self, c, p, _ctx):
        """Send one of the server's repeating messages now (the next one is counted from now).
        Returns False if it couldn't be sent (nobody online, or the server isn't running)."""
        if c.state != State.RUNNING:
            raise ActionError("The server isn't running.")
        m = next((m for m in S.plan(c.cfg)["messages"] if m.get("id") == p.get("id")), None)
        if m is None:
            raise ActionError("That message isn't there any more.")
        if not self.scheduler.send(c, self.scheduler.template(m.get("template"))):
            return False
        m["last"] = time.time()
        self.save()
        return True

    @action("schedule.countdown", "power")
    def _countdown(self, c, p, _ctx):
        """Start a restart countdown of this many minutes now."""
        if c.state != State.RUNNING:
            raise ActionError("The server isn't running.")
        self.scheduler.start_countdown(c, _int(p, "minutes", 1, 1440))
        return True

    @action("schedule.cancel", "power")
    def _cancel(self, c, p, _ctx):
        """Call off the coming restart (tell=True tells the players)."""
        self.scheduler.cancel(c, tell_players=_bool(p, "tell", True))
        return True

    @action("schedule.test", "schedule")
    def _test(self, c, p, _ctx):
        """Show a template (as it is in the editor) to everyone on the server now."""
        t = p.get("template")
        if not isinstance(t, dict):
            raise ActionError("No message to send.")
        t = _clean_template(dict(t, id=t.get("id") or "test", name=t.get("name") or "Test"))
        return self.scheduler.send(c, t, left=_int(p, "left", 0, 86400, 300), force=_bool(p, "force", True))

    # ---- one server: kits ------------------------------------------------------------
    def _kit_lists(self, c):
        """The server's own item, enchantment and potion names (None until they're known). On
        Bedrock only the enchantments and potions are checked (kits.py has them): the item list
        read from the server's files isn't complete enough to refuse items that aren't on it."""
        if not c.is_java:
            return None
        jar = os.path.join(c.directory, "server.jar")
        cmds = completion.load_java_cache(c.cfg.get("version"), jar) if os.path.isfile(jar) else None
        return cmds.lists if cmds else None

    def _kit(self, c, p):
        """The kit named by p["id"], or ActionError."""
        kid = p.get("id")
        kit = next((k for k in K.Kits.kits(c) if k["id"] == kid), None)
        if kit is None:
            raise ActionError("That kit isn't there any more.")
        return kit

    @staticmethod
    def _kits_supported(c):
        """Refuse kits on a Bedrock server too old for the kit script."""
        if not c.is_java and not K.bedrock_supported(c.cfg.get("version")):
            raise ActionError("Kits need Bedrock server 1.21.90 or newer. Update the server first.")

    @action("kits.set", "kits")
    def _kits_set(self, c, p, _ctx):
        """Replace the server's kits (checked against its Minecraft version's own items when they
        are known) and bring its kit pack up to date. Returns how the change applies: "reloaded",
        "later" (once the server has started), "start", "restart" (Bedrock: the kit add-on or
        the console setting starts with the server) or "none".

        On Bedrock the kit add-on needs the server setting content-log-console-output-enabled,
        which also shows other add-ons' messages in the console. If it's off, nothing is saved
        and "confirm" is returned: the user is told what it does, and the kits are sent again
        with console_log true to turn it on."""
        self._kits_supported(c)
        bedrock = not c.is_java
        try:
            new = K.clean_kits(p.get("kits"), self._kit_lists(c), bedrock)
        except K.KitError as e:
            raise ActionError(str(e))
        log_on = bedrock and (c.props.get(K.CONTENT_LOG) or "").strip().lower() == "true"
        if bedrock and K.live(new) and not log_on and not _bool(p, "console_log", False):
            return "confirm"
        c.cfg["kits"] = new
        ids = {k["id"] for k in new}
        c.cfg["kit_claims"] = {k: v for k, v in (c.cfg.get("kit_claims") or {}).items() if k in ids}
        self.save()
        if bedrock:
            return self._kits_bedrock(c, new, log_on)
        try:
            changed = c.write_kits()
        except OSError as e:
            raise ActionError(f"The kits were saved, but the server's kit data pack couldn't be written: {e}")
        if not changed:
            return "none"
        c.info(f"Kits saved ({len(new)} kit{'' if len(new) == 1 else 's'}).")
        if c.state == State.RUNNING:
            c.send("reload")
            return "reloaded"
        if c.is_active():
            self._kits_reload.add(c.cfg["id"])
            return "later"
        return "start"

    def _kits_bedrock(self, c, new, log_on):
        """kits.set's second half on Bedrock: the kit add-on and the console setting."""
        try:
            changed = c.write_kits()
            if K.live(new) and not log_on:
                c.props.save({K.CONTENT_LOG: "true"})
                c.cfg["kits_content_log"] = True    # turned on by the app: turned off with the last kit
                c.info(f"Turned on {K.CONTENT_LOG} in server.properties, so the app can see players "
                       "typing /kit. Other add-ons' warnings and errors now show in this console too.")
                changed = True
            elif not K.live(new) and log_on and c.cfg.pop("kits_content_log", False):
                c.props.save({K.CONTENT_LOG: "false"})
                c.info(f"Turned {K.CONTENT_LOG} off again in server.properties: there are no kits to claim.")
                changed = True
        except OSError as e:
            raise ActionError(f"The kits were saved, but the server's kit add-on couldn't be set up: {e}")
        finally:
            self.save()
        c.info(f"Kits saved ({len(new)} kit{'' if len(new) == 1 else 's'}).")
        if changed and c.is_active():
            c.info("Restart the server so players can use /kit." if K.live(new) else
                   "The kit add-on goes away when the server restarts.")
            return "restart"
        if changed:
            return "start"
        return "none"

    @action("kits.reset", "kits")
    def _kits_reset(self, c, p, _ctx):
        """Forget who claimed a kit (or, with player, only that player's claim), so they can
        claim it again."""
        kit = self._kit(c, p)
        claims = c.cfg.setdefault("kit_claims", {}).get(kit["id"]) or {}
        player = p.get("player")
        if player is None:
            n = len(claims)
            c.cfg["kit_claims"].pop(kit["id"], None)
            c.info(f"Kit “{kit['name']}” can be claimed again by everyone ({n} claim{'' if n == 1 else 's'} forgotten).")
        else:
            player = _str(p, "player", 32).lower()
            claims.pop(player, None)
            c.info(f"Kit “{kit['name']}” can be claimed again by {player}.")
        self.save()
        return True

    @action("kits.give", "kits")
    def _kits_give(self, c, p, _ctx):
        """Give a kit to an online player now (whoever may claim it, and however often): for
        trying a kit out, or as a gift. It doesn't count as their claim."""
        kit = self._kit(c, p)
        player = _str(p, "player", 32 if not c.is_java else 16)
        if c.state != State.RUNNING:
            raise ActionError("The server isn't running.")
        if player not in c.players:
            raise ActionError(f"{player} isn't online.")
        if not kit.get("items"):
            raise ActionError("That kit has no items yet.")
        if not kit.get("enabled", True):
            raise ActionError("That kit is turned off. Turn it on first.")
        if not c.is_java and not self.kits.ready(c):
            raise ActionError("The kit add-on isn't running yet. Restart the server first.")
        return self.kits.give(c, player, kit)

    # ---- portal users and the activity log ---------------------------------------------
    def _store(self):
        """The user list (ActionError if remote access isn't set up)."""
        if self.users is None:
            raise ActionError("Portal users need remote access to be set up.")
        return self.users

    def _target(self, session, p):
        """The user an action changes: they must exist, not be the one asking, and have no more
        than the one asking has (so nobody can change someone with more rights)."""
        name = p.get("name")
        rec = self._store().get(name)
        if rec is None:
            raise ActionError("There's no such user.")
        if session.user is not None and name == session.user:
            raise ActionError("You can't change your own account here.")
        if not session.root and not U.within(session, rec["perms"], rec["servers"], rec["commands"]):
            raise ActionError("That user has permissions you don't have, so you can't change them.")
        return name

    def _grants(self, session, p):
        """The permissions, servers and commands in p, checked, and no more than session has."""
        perms, servers, commands = U.clean_grants(p, PERMS)
        if not session.root and not U.within(session, perms, servers, commands):
            raise ActionError("You can only give permissions, servers and commands you have yourself.")
        return perms, servers, commands

    @action("users.list", USERS_VIEW, server=False)
    def _users_list(self, _c, _p, _ctx):
        """Every portal user (no passwords or secrets), and the permissions there are."""
        return {"users": self._store().list(), "perms": PERMS}

    @action("users.create", "users", server=False, job=True)
    def _users_create(self, _c, p, ctx):
        """Add a user: name, password, perms, servers (None = all), commands (None = any) and
        optionally totp_secret (an authenticator app already set up; otherwise it's set up at
        their first sign-in). The password is hashed in the background."""
        perms, servers, commands = self._grants(ctx.session, p)
        store, by = self._store(), ctx.session.name
        name, password, secret = p.get("name"), p.get("password"), p.get("totp_secret")

        def work(_p):
            """In the background: hash the password and add the user."""
            store.create(name, password, perms, servers, commands, by, secret)
            return store.public(name)
        self._job(ctx, work)

    @action("users.update", "users", server=False)
    def _users_update(self, _c, p, ctx):
        """Change what a user may do (perms, servers and commands together) and/or turn their
        account off or on (disabled)."""
        name = self._target(ctx.session, p)
        kw = {}
        if "perms" in p:
            kw["perms"], kw["servers"], kw["commands"] = self._grants(ctx.session, p)
        if "disabled" in p:
            kw["disabled"] = _bool(p, "disabled")
        self.users.update(name, **kw)
        return self.users.public(name)

    @action("users.set_password", "users", server=False, job=True)
    def _users_password(self, _c, p, ctx):
        """Give a user a new password (they're signed out everywhere). Hashed in the background."""
        name = self._target(ctx.session, p)
        password = p.get("password")
        self._job(ctx, lambda _p: self.users.set_password(name, password) or True)

    @action("users.reset_totp", "users", server=False)
    def _users_totp(self, _c, p, ctx):
        """Set a user's authenticator (totp_secret), or clear it so they set one up at their
        next sign-in. They're signed out everywhere."""
        name = self._target(ctx.session, p)
        self.users.set_totp(name, p.get("totp_secret"))
        return True

    @action("users.unlock", "users", server=False)
    def _users_unlock(self, _c, p, ctx):
        """Let a user who was locked out (too many wrong tries) sign in again now."""
        self.users.unlock(self._target(ctx.session, p))
        return True

    @action("users.delete", "users", server=False)
    def _users_delete(self, _c, p, ctx):
        """Remove a user (they're signed out everywhere)."""
        self.users.delete(self._target(ctx.session, p))
        return True

    @action("account.password", "view", server=False, job=True)
    def _account_password(self, _c, p, ctx):
        """A portal user changes their own password (current_password, password). They're
        signed out everywhere, this browser included, and sign in again with the new one.
        The passwords are checked and hashed in the background."""
        name = ctx.session.user
        if name is None:
            raise ActionError("Only portal users have a portal password.")
        store = self._store()
        cur, new = p.get("current_password"), p.get("password")

        def work(_p):
            """In the background: check the current password, then set the new one."""
            if store.check_password(name, cur if isinstance(cur, str) else "") is None:
                raise ActionError("Your current password isn't right.")
            store.set_password(name, new)
            return True
        self._job(ctx, work)

    @action("audit.list", "audit", server=False)
    def _audit_list(self, _c, p, _ctx):
        """The newest activity log entries (limit, and before: a time to page back from)."""
        if self.audit is None:
            raise ActionError("The activity log needs remote access to be set up.")
        before = p.get("before")
        if before is not None and not isinstance(before, (int, float)):
            raise ActionError("Bad time.")
        return self.audit.recent(_int(p, "limit", 1, 500, 200), before)


def _commands_json(cmds):
    """A completion.Commands as plain data for a window: its tree and name lists."""
    lists = {k: v for k, v in cmds.lists.items() if k != "command"}
    return {"tree": cmds.tree, "lists": lists, "exact": cmds.exact}


def _free(path):
    """Free bytes on the drive holding path (or its nearest existing parent folder)."""
    while path and not os.path.exists(path):
        path = os.path.dirname(path)
    try:
        return shutil.disk_usage(path or "/").free
    except OSError:
        return 0


def _device(path):
    """The drive (st_dev) of path or its nearest existing parent folder."""
    while path and not os.path.exists(path):
        path = os.path.dirname(path)
    try:
        return os.stat(path or "/").st_dev
    except OSError:
        return None
