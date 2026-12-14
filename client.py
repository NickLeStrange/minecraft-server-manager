# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The desktop app's side of the background service (service.py).

ServiceClient connects to the service's socket (starting the service if it isn't running), sends
actions and hands their answers and the service's events to the GTK main loop.

The window works with mirror objects that look like the service's own: a RemoteController per
server (state, players, console lines, settings, server.properties…, kept up to date by events),
a RemoteScheduler for the restart countdowns and a CommandProvider for auto-complete. Changing
anything means asking the service; the mirrors change when the service says it changed.

Settings that only concern this window (the selected server, the resources panel, the tray) are
kept in ~/.config/mc-server-manager/ui.json.
"""

import json
import os
import pwd
import shutil
import socket
import tempfile
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime

from gi.repository import GLib

import completion
import core
import service
from core import State

HERE = os.path.dirname(os.path.abspath(__file__))
UI_FILE = os.path.join(core.CONFIG_DIR, "ui.json")
UI_KEYS = ("selected", "resources_panel", "tray")


class ServiceError(Exception):
    """The service refused an action (the message says why) or couldn't be reached."""


def system_mode():
    """True when remote access is set up, so the servers run in the system service.
    MCSM_USER_SERVICE=1 uses a per-user service anyway (for development and tests)."""
    if os.environ.get("MCSM_USER_SERVICE") == "1":
        return False
    return service.install_info() is not None


def stage_files(paths, spool):
    """Copy pack files or folders into a new folder in the system service's incoming folder
    (it can't read the user's home). Returns the copies' paths. Runs in a worker thread."""
    drop = tempfile.mkdtemp(prefix="add-", dir=spool)
    try:
        out = []
        for p in paths:
            dst = os.path.join(drop, os.path.basename(p.rstrip("/")) or "pack")
            if os.path.isdir(p):
                shutil.copytree(p, dst, symlinks=False)
            else:
                shutil.copyfile(p, dst)
            out.append(dst)
        # The incoming folder gives the service its access through ACLs, and an ACL only allows
        # what the group part of a file's mode allows (mkdtemp makes the folder 0700, which would
        # shut the service out). Open everything to the group, so the service can read the
        # copies and delete them once they're added; "other" stays shut out.
        os.chmod(drop, 0o770)
        for root, dirs, files in os.walk(drop):
            for d in dirs:
                os.chmod(os.path.join(root, d), 0o770)
            for f in files:
                os.chmod(os.path.join(root, f), 0o660)
        return out
    except BaseException:
        shutil.rmtree(drop, ignore_errors=True)
        raise


# --------------------------------------------------------------------------
# The connection
# --------------------------------------------------------------------------

class ServiceClient:
    """A connection to the service. Events go to on_event(ev) on the main loop; on_lost() is
    called if the connection breaks."""

    def __init__(self, on_event, on_lost=None):
        """Connect (starting the service if needed); raises ServiceError if that fails."""
        self.on_event = on_event
        self.on_lost = on_lost
        self._next = 1
        self._lock = threading.Lock()
        self._wait = {}       # id -> [threading.Event, reply] for call_sync
        self._cb = {}         # id -> (on_done, on_progress) for call
        self.outdated = False   # True: the service runs an older version of the app's code
        self.system = system_mode()
        self._open()
        hello = self.call_sync("service.hello")
        if self.system:
            # the system service is updated through Remote Access (it needs the password)
            self.outdated = hello.get("code") != service.CODE_ID
        elif hello.get("code") != service.CODE_ID or hello.get("protocol") != service.PROTOCOL:
            # left running from before an update: replace it if it's idle, else carry on with it
            if self.call_sync("service.stop") is True:
                self._wait_gone()
                self._open()
                hello = self.call_sync("service.hello")
            self.outdated = hello.get("code") != service.CODE_ID
        self.session = hello["session"]
        self.protocol = hello["protocol"]
        self.service_version = hello.get("version")   # the running service's app version

    def _open(self):
        """Connect (starting the service if needed) and start reading."""
        self.sock = self._connect()
        self.closed = False
        threading.Thread(target=self._read, daemon=True).start()

    def _wait_gone(self):
        """Wait (up to 10 seconds) for a service that was told to quit to go away."""
        self.closed = True      # the old connection's end is expected
        end = time.monotonic() + 10
        while time.monotonic() < end and os.path.exists(service.socket_path()):
            time.sleep(0.1)
        time.sleep(0.3)

    # ---- connecting ----------------------------------------------------------
    def _try(self):
        """One attempt at connecting; returns the socket or None. The program answering must be
        this user's own service, or for the system service the mcserver user's."""
        try:
            want = pwd.getpwnam(service.SYSTEM_USER).pw_uid if self.system else os.getuid()
        except KeyError:
            return None
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.connect(service.socket_path(self.system))
            if service.peer_uid(s) != want:   # someone else's: never talk to it
                s.close()
                return None
            return s
        except OSError:
            s.close()
            return None

    @staticmethod
    def start_service(extract=False):
        """Start the service in the background (from the AppImage, or service.py next to this
        file), detached from the app so it keeps running when the window closes. Returns the
        process.

        From an AppImage, the service is a second run of the AppImage, which mounts it with FUSE.
        Where that isn't possible (no FUSE, or a sandbox such as firejail), extract=True runs it
        with --appimage-extract-and-run instead: unpacked into a temporary folder, which needs
        no FUSE and is removed when the service ends."""
        appimage = os.environ.get("APPIMAGE")
        if appimage and os.path.isfile(appimage):
            cmd = [appimage] + (["--appimage-extract-and-run"] if extract else []) + ["--service"]
            env = core.host_env()
        else:
            cmd = [sys.executable, os.path.join(HERE, "service.py")]
            env = dict(os.environ)
        return subprocess.Popen(cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)

    def _connect(self):
        """Connect, starting the service and waiting up to 20 seconds for it if needed."""
        s = self._try()
        if s:
            return s
        if self.system:
            for _ in range(50):          # it may be restarting
                time.sleep(0.2)
                s = self._try()
                if s:
                    return s
            raise ServiceError("The system background service isn't running. Start it with:\n"
                               "sudo systemctl start mc-server-manager\n"
                               "Its log: journalctl -u mc-server-manager")
        proc = self.start_service()
        extracted = False
        end = time.monotonic() + 20
        while time.monotonic() < end:
            time.sleep(0.1)
            s = self._try()
            if s:
                return s
            # The AppImage couldn't start it (it ended at once, e.g. without FUSE): once, try
            # again unpacked, which takes a few seconds longer.
            if not extracted and proc.poll() not in (None, 0) and os.environ.get("APPIMAGE"):
                extracted = True
                proc = self.start_service(extract=True)
                end = time.monotonic() + 40
        raise ServiceError("The background service didn't start. Its log is in "
                           + os.path.join(GLib.get_user_cache_dir(), "mc-server-manager", "service.log"))

    # ---- talking -------------------------------------------------------------
    def _send(self, msg):
        """Write one message (any thread)."""
        data = (json.dumps(msg, separators=(",", ":")) + "\n").encode()
        with self._lock:
            try:
                self.sock.sendall(data)
            except OSError as e:
                raise ServiceError(f"Lost the connection to the background service: {e}")

    def _id(self):
        """A new request id."""
        with self._lock:
            n = self._next
            self._next += 1
            return n

    def call(self, name, params=None, on_done=None, on_progress=None):
        """Run an action without waiting. on_done(ok, value_or_error) and on_progress(done,
        total, text) are called on the main loop."""
        rid = self._id()
        self._cb[rid] = (on_done, on_progress)
        try:
            self._send({"id": rid, "call": name, "params": params or {}})
        except ServiceError as e:
            self._cb.pop(rid, None)
            if on_done:
                GLib.idle_add(lambda: (on_done(False, str(e)), False)[1])

    def call_sync(self, name, params=None, timeout=15):
        """Run a quick action and wait for its answer. Raises ServiceError if it fails."""
        rid = self._id()
        slot = [threading.Event(), None]
        self._wait[rid] = slot
        try:
            self._send({"id": rid, "call": name, "params": params or {}})
            if not slot[0].wait(timeout):
                raise ServiceError("The background service didn't answer.")
        finally:
            self._wait.pop(rid, None)
        msg = slot[1]
        if not msg.get("ok"):
            raise ServiceError(msg.get("error") or "Failed.")
        return msg.get("value")

    def _read(self):
        """Reader thread: answers for call_sync are handed over at once; everything else goes
        to the main loop, in order."""
        buf = b""
        sock = self.sock
        try:
            while True:
                data = sock.recv(262144)
                if not data:
                    break
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    try:
                        msg = json.loads(line)
                    except ValueError:
                        continue
                    rid = msg.get("id") if "ev" not in msg else None
                    slot = self._wait.get(rid)
                    if slot is not None and "progress" not in msg:
                        slot[1] = msg
                        slot[0].set()
                    else:
                        GLib.idle_add(self._dispatch, msg)
        except OSError:
            pass
        GLib.idle_add(self._lost, sock)

    def _dispatch(self, msg):
        """Main loop: deliver an event, a progress report or an answer."""
        if "ev" in msg:
            self.on_event(msg)
            return False
        rid = msg.get("id")
        cbs = self._cb.get(rid)
        if not cbs:
            return False
        on_done, on_progress = cbs
        if "progress" in msg:
            if on_progress:
                on_progress(*msg["progress"])
            return False
        self._cb.pop(rid, None)
        if on_done:
            on_done(bool(msg.get("ok")), msg.get("value") if msg.get("ok") else msg.get("error"))
        return False

    def _lost(self, sock=None):
        """The connection broke: fail what's waiting and tell the window."""
        if self.closed or (sock is not None and sock is not self.sock):
            return False
        self.closed = True
        for on_done, _ in list(self._cb.values()):
            if on_done:
                on_done(False, "Lost the connection to the background service.")
        self._cb.clear()
        if self.on_lost:
            self.on_lost()
        return False

    def close(self):
        """Hang up (the service keeps running)."""
        self.closed = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
            self.sock.close()
        except OSError:
            pass


# --------------------------------------------------------------------------
# Mirrors
# --------------------------------------------------------------------------

def merge(dst, src):
    """Make dict dst equal to src, changing it in place, so the window's references to parts of
    it (a schedule entry being edited…) stay valid. Lists of dicts with an "id" keep their
    objects. Returns the top-level keys that changed."""
    changed = set()
    for k in list(dst):
        if k not in src:
            del dst[k]
            changed.add(k)
    for k, v in src.items():
        if dst.get(k) == v and k in dst:
            continue
        changed.add(k)
        old = dst.get(k)
        if isinstance(v, dict) and isinstance(old, dict):
            merge(old, v)
        elif isinstance(v, list) and isinstance(old, list):
            merge_list(old, v)
        else:
            dst[k] = v
    return changed


def merge_list(dst, src):
    """Make list dst equal to src in place, keeping dict items that have the same "id"."""
    by_id = {x.get("id"): x for x in dst if isinstance(x, dict) and x.get("id")}
    out = []
    for item in src:
        old = by_id.get(item.get("id")) if isinstance(item, dict) else None
        if old is not None:
            merge(old, item)
            out.append(old)
        else:
            out.append(item)
    dst[:] = out


class RemoteProps:
    """A server's server.properties as last sent by the service (read-only here: changes go
    through the server.props.save action)."""

    def __init__(self, snap):
        """snap: {"exists", "mtime", "values", "order", "desc"}."""
        self._exists = snap.get("exists", False)
        self.mtime = snap.get("mtime")
        self.values = snap.get("values", {})
        self.order = snap.get("order", [])
        self.desc = snap.get("desc", {})

    def exists(self):
        """True if the file exists."""
        return self._exists

    def get(self, key, default=None):
        """A setting's value."""
        return self.values.get(key, default)


class _St:
    """A server's restart countdown, as the Schedule tab reads it."""

    def __init__(self, d):
        """d: the "sched" part of the service's events."""
        self.target = d.get("target")
        self.manual = d.get("manual", False)
        self.warned = d.get("warned", False)


class RemoteController:
    """Mirror of one server: looks like core.ServerController to the window. Actions are sent to
    the service; the attributes are updated from its events."""

    MAX_LOG = core.ServerController.MAX_LOG

    def __init__(self, client, snap):
        """snap: what actions.Host.snapshot gave for this server."""
        self.client = client
        self.cfg = snap["cfg"]
        self.log_lines = deque((tuple(x) for x in snap["log"]), maxlen=self.MAX_LOG)
        self.stats = deque((tuple(s) for s in snap["stats"]),
                           maxlen=core.STATS_SECONDS // core.STATS_INTERVAL + 5)
        self.sched = snap.get("sched") or {}
        self._sched_at = time.time()
        self._props = RemoteProps(snap["props"])
        self._listeners = []
        self._set_status(snap["status"])

    def _set_status(self, st):
        """Take in a status dict from the service."""
        self.state = st["state"]
        self.running = st["running"]
        self.started_at = st["started_at"]
        self.last_exit = st["last_exit"]
        self.busy_label = st["busy_label"]
        self.players = st["players"]
        self.max_players = st["max_players"]

    # ---- like ServerController ------------------------------------------------
    @property
    def id(self):
        """The server's id."""
        return self.cfg["id"]

    @property
    def is_java(self):
        """True for Java Edition."""
        return self.cfg["type"] == "java"

    @property
    def directory(self):
        """The server folder."""
        return self.cfg["dir"]

    @property
    def props(self):
        """server.properties, as last sent."""
        return self._props

    def port(self):
        """The port players connect to."""
        return self._props.get("server-port") or str(core.DEFAULT_PORT[self.cfg["type"]])

    def is_active(self):
        """True while starting, running, stopping or restarting."""
        return self.state in State.ACTIVE

    def required_java(self):
        """The Java version the server needs."""
        try:
            return int(self.cfg.get("java_major") or 21)
        except (TypeError, ValueError):
            return 21

    def max_memory(self):
        """Java maximum memory in bytes (None for Bedrock)."""
        return int(self.cfg.get("mem_max", 2048)) * 1048576 if self.is_java else None

    def world_dir(self):
        """The active world's folder."""
        name = self._props.get("level-name") or ("world" if self.is_java else "Bedrock level")
        if self.is_java:
            return os.path.join(self.directory, name)
        return os.path.join(self.directory, "worlds", name)

    def connect(self, cb):
        """Register cb(ctrl, what, data): "log", "state", "players", "progress", "info", "props",
        "cfg" (data = the settings keys that changed, by someone else) and "completion"."""
        self._listeners.append(cb)

    def disconnect(self, cb):
        """Stop telling cb (see connect)."""
        if cb in self._listeners:
            self._listeners.remove(cb)

    def _emit(self, what, data=None):
        """Tell listeners."""
        for cb in list(self._listeners):
            cb(self, what, data)

    # ---- actions ---------------------------------------------------------------
    def call(self, name, params=None, on_done=None, on_progress=None):
        """Run an action for this server without waiting."""
        self.client.call(name, dict(params or {}, server=self.id), on_done, on_progress)

    def call_sync(self, name, params=None):
        """Run a quick action for this server and return its answer (ServiceError if refused)."""
        return self.client.call_sync(name, dict(params or {}, server=self.id))

    def _try(self, name, params=None, default=False):
        """call_sync, but a refusal is written in the console and gives default."""
        try:
            return self.call_sync(name, params)
        except ServiceError as e:
            self.log(str(e), "error", local=True)
            return default

    def start(self):
        """Start the server."""
        return self._try("server.start")

    def stop(self):
        """Stop the server."""
        self._try("server.stop")

    def restart(self):
        """Restart the server."""
        self._try("server.restart")

    def kill(self):
        """Kill the server."""
        self._try("server.kill")

    def send(self, command):
        """Send a console command; False if it wasn't sent."""
        return bool(self._try("server.send", {"command": command}))

    def info(self, text):
        """Write a message from the app in the console (it shows in every window)."""
        self._try("server.note", {"text": text})

    def log(self, text, tag=None, local=False):
        """Write a console line. local=True shows it in this window only."""
        if local:
            self._on_log([text, tag])
        else:
            self._try("server.note", {"text": text, "tag": tag, "raw": True})

    # ---- events ----------------------------------------------------------------
    def _on_log(self, data):
        """A console line."""
        line = (data[0], data[1])
        self.log_lines.append(line)
        self._emit("log", line)

    def on_event(self, ev):
        """A "server" event from the service."""
        what = ev["what"]
        if "status" in ev:
            self._set_status(ev["status"])
        if "props" in ev:
            self._props = RemoteProps(ev["props"])
        if what == "log":
            self._on_log(ev["data"])
        elif what == "progress":
            self.busy_label = ev.get("label")
            self._emit("progress", tuple(ev["data"]))
        elif what in ("state", "players", "info", "props", "completion"):
            self._emit(what)

    def on_cfg(self, cfg, mine):
        """New settings from the service. Listeners hear about changes others made."""
        changed = merge(self.cfg, cfg)
        if changed and not mine:
            self._emit("cfg", changed)

    def on_stats(self, sample):
        """A CPU/memory sample."""
        self.stats.append(tuple(sample))

    def on_sched(self, sched):
        """The restart countdown (every second)."""
        self.sched = sched
        self._sched_at = time.time()


class RemoteScheduler:
    """The restart countdowns as the window reads them (the service runs the schedules)."""

    def countdown_left(self, c):
        """Seconds until a restart being warned about now, else None."""
        left = c.sched.get("left")
        return None if left is None else max(0.0, left - (time.time() - c._sched_at))

    def next_restart(self, c):
        """When the next restart is, or None."""
        return c.sched.get("next")

    def play(self, c):
        """The server's play time: see Scheduler.play_info ({"on": False} when it's off)."""
        return c.sched.get("play") or {"on": False}

    def play_left(self, c):
        """Seconds until play time ends, while players are being warned about it, else None."""
        left = self.play(c).get("left")
        return None if left is None else max(0.0, left - (time.time() - c._sched_at))

    def _st(self, c):
        """The countdown's target, whether it was started by hand and whether players were warned."""
        return _St(c.sched)

    def cancel(self, c, tell_players=True):
        """Call off the coming restart."""
        c._try("schedule.cancel", {"tell": tell_players})
        c.sched = dict(c.sched, left=None, target=None, manual=False)

    def start_countdown(self, c, minutes):
        """Start a restart countdown now."""
        c._try("schedule.countdown", {"minutes": int(minutes)})

    def send(self, c, template, left=300, force=True):
        """Show a template to everyone on the server now (for testing it)."""
        return bool(c._try("schedule.test", {"template": template, "left": int(left), "force": force}))


class CommandProvider:
    """The command lists for auto-complete, from the service, with the app's own list for Java
    servers until theirs is ready."""

    def __init__(self, java_fallback_grammar):
        """java_fallback_grammar: the app's command grammar (used until a server's own is ready)."""
        self._fallback = completion.fallback_java(java_fallback_grammar)
        self._cmds = {}       # server id -> Commands
        self._asking = set()

    def forget(self, sid):
        """Drop a server's list (its version changed, or a new list is ready)."""
        self._cmds.pop(sid, None)

    def get(self, ctrl, on_ready=None):
        """The Commands for a server, never waiting: asks the service the first time and calls
        on_ready() when the answer is in."""
        sid = ctrl.id
        if sid in self._cmds:
            return self._cmds[sid]
        if sid not in self._asking:
            self._asking.add(sid)

            def got(ok, res):
                """The service answered."""
                self._asking.discard(sid)
                if not ok:
                    return
                if res.get("fallback"):
                    if not ctrl.is_java:
                        return
                    self._cmds[sid] = self._fallback
                    return     # the service sends "completion" when the real list is ready
                self._cmds[sid] = completion.Commands(res["tree"], res["lists"], res["exact"])
                if on_ready:
                    on_ready()
            ctrl.call("server.completion", on_done=got)
        return self._fallback if ctrl.is_java else None


# --------------------------------------------------------------------------
# What the window reads as its "cfg"
# --------------------------------------------------------------------------

class WindowConfig:
    """Looks like core.AppConfig to the window: .servers (the mirrors' settings, in order) and
    .data (the templates from the service, plus this window's own preferences). save() saves the
    preferences only; everything else is changed through actions."""

    def __init__(self):
        """Load this window's preferences (taking them from servers.json the first time)."""
        self.servers = []
        self.data = {"templates": []}
        prefs = {}
        try:
            with open(UI_FILE) as f:
                prefs = json.load(f)
        except (OSError, ValueError):
            try:
                with open(core.CONFIG_FILE) as f:
                    old = json.load(f)
                prefs = {k: old[k] for k in UI_KEYS if k in old}
            except (OSError, ValueError, TypeError):
                pass
        if isinstance(prefs, dict):
            self.data.update({k: v for k, v in prefs.items() if k in UI_KEYS})

    def save(self):
        """Save this window's preferences."""
        os.makedirs(core.CONFIG_DIR, exist_ok=True)
        tmp = UI_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump({k: self.data[k] for k in UI_KEYS if k in self.data}, f, indent=2)
        os.replace(tmp, UI_FILE)


def parse_when(b):
    """A backup entry from backups.list with its time as a datetime again."""
    return dict(b, when=datetime.fromisoformat(b["when"]))
