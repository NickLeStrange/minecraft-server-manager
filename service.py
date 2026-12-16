#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The background service: keeps the servers running, whether or not the app's window is open.

It owns every server through one actions.Host and answers on a Unix socket that only this user
can reach (the folder it is in is private to the user, and every connection's user id is checked
with SO_PEERCRED). The desktop app (client.py) connects to it, and starts it when it isn't
running. Only one service runs per user (a lock file makes sure).

The protocol is one JSON object per line, in both directions:
  app -> service   {"id": 7, "call": "server.start", "params": {"server": "…"}}
  service -> app   {"id": 7, "ok": true, "value": …}  or  {"id": 7, "ok": false, "error": "…"}
                   {"id": 7, "progress": [done, total, text]}     (while a job runs)
                   {"ev": "server", …}                             (events, see actions.Host)

The service quits by itself after ten minutes with no window connected, no server running and
nothing being done. Start it by hand with `python3 service.py` (or `AppImage --service`);
--foreground keeps its log on the terminal.

With --system (remote access set up, see system.py) it runs instead as the system user mcserver,
started by systemd: the socket is /run/mc-server-manager/service.sock, only the user who set up
remote access (and root) may connect, it never quits by itself and its log is in the journal.
"""

import fcntl
import glob
import hashlib
import json
import os
import pwd
import queue
import re
import signal
import socket
import stat
import struct
import sys
import threading
import time

import gi
from gi.repository import GLib  # noqa: E402

import actions
import version

PROTOCOL = 1                    # bumped when the app and the service stop understanding each other
MAX_LINE = 4 * 1024 * 1024      # longest request accepted (bytes)
MAX_QUEUE = 20000               # messages waiting for a slow window before it is cut off
IDLE_EXIT = 600                 # seconds with nothing to do before the service quits
LOG_MAX = 5 * 1024 * 1024
SYSTEM = os.environ.get("MCSM_SYSTEM") == "1" or "--system" in sys.argv
SYSTEM_RUN_DIR = os.environ.get("MCSM_RUNTIME_DIR") or "/run/mc-server-manager"
INSTALL_FILE = os.environ.get("MCSM_INSTALL_FILE") or "/etc/mc-server-manager/install.json"
SYSTEM_USER = "mcserver"


def install_info():
    """The system set-up's settings (who the owner is…), or None when it isn't set up."""
    try:
        with open(INSTALL_FILE) as f:
            info = json.load(f)
        return info if isinstance(info, dict) else None
    except (OSError, ValueError):
        return None


def code_id():
    """A fingerprint of the app's code and the portal's pages. The app compares it with the running service's, so a
    service left running from before an update is replaced by the new one."""
    h = hashlib.sha256()
    base = os.path.dirname(os.path.abspath(__file__))
    files = glob.glob(os.path.join(base, "*.py")) + glob.glob(os.path.join(base, "portal", "*"))
    for f in sorted(files, key=lambda x: os.path.relpath(x, base)):
        with open(f, "rb") as fh:
            h.update(os.path.relpath(f, base).encode() + b"\0" + fh.read())
    return h.hexdigest()[:16]


def runtime_dir():
    """The private folder holding the socket and the lock: $XDG_RUNTIME_DIR/mc-server-manager.

    It is created with mode 0700, and refused if it is a link, belongs to someone else or can be
    reached by other users (so nobody else can put a fake service in its place).
    """
    base = os.environ.get("XDG_RUNTIME_DIR")
    if not base or not os.path.isdir(base):
        base = os.path.join(GLib.get_user_cache_dir(), "mc-server-manager")
        os.makedirs(base, mode=0o700, exist_ok=True)
    d = os.path.join(base, "mc-server-manager")
    try:
        os.mkdir(d, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(d)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
        raise RuntimeError(f"{d} is not a folder of this user's.")
    if st.st_mode & 0o077:
        os.chmod(d, 0o700)
    return d


def socket_path(system=None):
    """Where the service listens: the user's own, or the system one (system=True)."""
    if SYSTEM if system is None else system:
        return os.path.join(SYSTEM_RUN_DIR, "service.sock")
    return os.path.join(runtime_dir(), "service.sock")


def allowed_uids():
    """Who may connect: this user; or, for the system service, root and the set-up's owner."""
    if not SYSTEM:
        return {os.getuid()}
    info = install_info() or {}
    return {0, os.getuid()} | {u for u in info.get("owner_uids", []) if isinstance(u, int)}


def peer_uid(sock):
    """The user id of the program at the other end of a Unix socket."""
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


class Connection:
    """One connected window: a reader thread, a writer thread and its session."""

    def __init__(self, service, sock, uid):
        """sock: the accepted socket, uid: who is at the other end. Messages are read on a
        thread and handled on the main loop."""
        self.service = service
        self.sock = sock
        try:
            name = pwd.getpwuid(uid).pw_name
        except KeyError:
            name = str(uid)
        # root is the set-up helper, run through pkexec after the owner typed their password
        self.session = (actions.root_session("administrator") if uid == 0 and SYSTEM
                        else actions.owner_session(f"{name} (desktop)"))
        self.out = queue.Queue(MAX_QUEUE)
        self.closed = False
        threading.Thread(target=self._read, daemon=True).start()
        threading.Thread(target=self._write, daemon=True).start()

    def send(self, msg):
        """Queue a message for the window (any thread). A window that stops reading is cut off."""
        if self.closed:
            return
        try:
            self.out.put_nowait(json.dumps(msg, separators=(",", ":"), default=str) + "\n")
        except queue.Full:
            self.close(at_once=True)

    def close(self, at_once=False):
        """Hang up (any thread), once what is queued has been sent (at_once: right away)."""
        if self.closed:
            return
        self.closed = True
        try:
            self.out.put_nowait(None)
        except queue.Full:
            at_once = True
        if at_once:
            self._hang_up()
        GLib.idle_add(lambda: (self.service.gone(self), False)[1])

    def _hang_up(self):
        """Shut the socket (which also ends the reader thread)."""
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _write(self):
        """Writer thread: send queued messages in order, then hang up."""
        while True:
            line = self.out.get()
            if line is None:
                break
            try:
                self.sock.sendall(line.encode())
            except OSError:
                break
        self.close(at_once=True)
        self._hang_up()
        try:
            self.sock.close()
        except OSError:
            pass

    def _read(self):
        """Reader thread: split the stream into lines and hand each request to the main loop."""
        buf = b""
        try:
            while True:
                data = self.sock.recv(65536)
                if not data:
                    break
                buf += data
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if line.strip():
                        try:
                            msg = json.loads(line)
                        except ValueError:
                            self.send({"error": "Bad message."})
                            continue
                        GLib.idle_add(self._handle, msg)
                if len(buf) > MAX_LINE:
                    break
        except OSError:
            pass
        self.close()

    def _handle(self, msg):
        """Main loop: run one request and send the answer back."""
        if not isinstance(msg, dict) or not isinstance(msg.get("call"), str):
            return False
        rid = msg.get("id")

        def reply(ok, value):
            """Send the answer (once)."""
            self.send({"id": rid, "ok": True, "value": value} if ok else {"id": rid, "ok": False, "error": value})

        def progress(done, total, text=""):
            """Send a job's progress."""
            self.send({"id": rid, "progress": [done, total, text]})
        self.service.jobs += 1
        done_once = []

        def finished(ok, value):
            """Count the job as done, and answer."""
            if not done_once:
                done_once.append(1)
                self.service.jobs -= 1
            reply(ok, value)
        self.service.host.call(self.session, msg["call"], msg.get("params") or {}, finished, progress)
        return False


class Service:
    """The socket server, the Host and the idle timer."""

    def __init__(self):
        """Take the lock (or exit if another service runs), create the Host and listen."""
        d = SYSTEM_RUN_DIR if SYSTEM else runtime_dir()
        if SYSTEM:
            st = os.lstat(d)
            if not os.path.isdir(d) or os.path.islink(d) or st.st_uid != os.getuid():
                raise SystemExit(f"{d} must be a folder of this user's (systemd's RuntimeDirectory).")
        self.lock = open(os.path.join(d, "service.lock"), "w")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("The service is already running.", file=sys.stderr)
            sys.exit(0)
        self.loop = GLib.MainLoop()
        self.conns = []
        self.jobs = 0
        self.idle_since = time.monotonic()
        self.stopping = False
        self.portal = None
        self.host = actions.Host(self.broadcast)
        self.host.service = self
        path = socket_path()
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        # the system socket can be opened by anyone, but only allowed users are answered
        old = os.umask(0o111 if SYSTEM else 0o177)
        try:
            self.sock.bind(path)
        finally:
            os.umask(old)
        self.sock.listen(16)
        threading.Thread(target=self._accept, daemon=True).start()
        if not SYSTEM:
            GLib.timeout_add_seconds(15, self._check_idle)
        try:
            gi.require_version("GLibUnix", "2.0")
            from gi.repository import GLibUnix
            add_signal = GLibUnix.signal_add
        except (ValueError, ImportError, AttributeError):      # older GLib (2.80 has GLibUnix without it)
            add_signal = GLib.unix_signal_add
        for sig in (signal.SIGTERM, signal.SIGINT):
            add_signal(GLib.PRIORITY_HIGH, sig, self._on_signal)
        print(f"Service started (pid {os.getpid()}), listening on {path}", flush=True)
        if SYSTEM:
            self.apply_portal()

    def apply_portal(self):
        """Start or stop the web portal to match its settings (/etc/mc-server-manager/portal.json,
        written by the set-up helper). Returns True if it's running."""
        import portal
        want = bool(portal.read_config().get("enabled"))
        if want and self.portal is None:
            p = portal.Portal(self.host, os.path.join(SYSTEM_RUN_DIR, "portal", "portal.sock"))
            try:
                p.start()
                self.portal = p
            except (OSError, RuntimeError) as e:
                print(f"The web portal couldn't start: {e}", flush=True)
        elif not want and self.portal is not None:
            self.portal.stop()
            self.portal = None
            print("Web portal stopped.", flush=True)
        return self.portal is not None

    def _accept(self):
        """Accept thread: take connections from this user only."""
        while True:
            try:
                s, _ = self.sock.accept()
            except OSError:
                return
            try:
                uid = peer_uid(s)
            except OSError:
                s.close()
                continue
            if uid not in allowed_uids():
                print(f"Refused a connection from user {uid}.", flush=True)
                s.close()
                continue
            GLib.idle_add(self._add, s, uid)

    def _add(self, s, uid):
        """Main loop: start serving a new connection."""
        self.conns.append(Connection(self, s, uid))
        return False

    def _on_signal(self):
        """SIGTERM (systemd stopping the service) or Ctrl+C: stop the servers safely, then quit."""
        print("Asked to stop: stopping the servers first.", flush=True)
        self.stop_all_and_quit()
        return True

    def gone(self, conn):
        """A window hung up."""
        if conn in self.conns:
            self.conns.remove(conn)
            self.idle_since = time.monotonic()

    def broadcast(self, ev):
        """Send an event to every window allowed to see it."""
        for c in list(self.conns):
            out = actions.event_for(c.session, ev)
            if out is not None:
                c.send(out)
        if self.portal is not None:
            self.portal.broadcast(ev)

    def busy(self):
        """True while windows are connected, servers run or jobs are being done."""
        return bool(self.conns) or self.jobs > 0 or not self.host.all_stopped()

    def _check_idle(self):
        """Every 15 seconds: quit after IDLE_EXIT seconds with nothing to do."""
        if self.busy():
            self.idle_since = time.monotonic()
        elif time.monotonic() - self.idle_since > IDLE_EXIT:
            print("Nothing to do for a while: quitting.", flush=True)
            self.quit()
        return True

    def stop_all_and_quit(self):
        """Stop every server safely, then quit (the app's "Stop Servers & Quit")."""
        if self.stopping:
            return
        self.stopping = True
        self.host.stop_all()

        def check():
            """Polled: quit once every server has exited."""
            if self.host.all_stopped():
                self.quit()
                return False
            return True
        GLib.timeout_add(300, check)

    def quit(self):
        """Close the socket and leave the main loop."""
        try:
            self.sock.close()
            os.unlink(socket_path())
            if self.portal is not None:
                self.portal.stop()
        except OSError:
            pass

        def end():
            """A moment later (so the answer to "service.stop" is sent first): hang up and stop."""
            for c in list(self.conns):
                c.close()
            GLib.timeout_add(300, lambda: (self.loop.quit(), False)[1])
            return False
        GLib.timeout_add(100, end)

    def run(self):
        """Run until told to quit."""
        self.loop.run()


@actions.action("service.hello", "view", server=False)
def _service_hello(host, _c, _p, ctx):
    """The service's protocol version and this connection's session id."""
    return {"protocol": PROTOCOL, "session": ctx.session.id, "pid": os.getpid(), "code": CODE_ID,
            "system": SYSTEM, "version": version.VERSION}


@actions.action("service.identify", "view", server=False)
def _service_identify(host, _c, p, ctx):
    """For the set-up helper (root only): name the person whose password allowed this, so the
    activity log says who made the change."""
    if not ctx.session.root:
        raise actions.ActionError("You don't have permission to do that.")
    who = p.get("user")
    if not isinstance(who, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,32}", who):
        raise actions.ActionError("Bad user name.")
    ctx.session.name = f"{who} (desktop, password confirmed)"
    return True


@actions.action("portal.apply", "view", server=False)
def _portal_apply(host, _c, _p, ctx):
    """For the set-up helper (root only): start or stop the portal to match its settings."""
    if not ctx.session.root or not SYSTEM:
        raise actions.ActionError("You don't have permission to do that.")
    return host.service.apply_portal()


@actions.action("service.stop", actions.LOCAL, server=False)
def _service_stop(host, _c, p, _ctx):
    """Quit the service. stop_servers=True stops the running servers first; otherwise the
    service only quits when nothing runs (returns False if something does)."""
    if SYSTEM:
        raise actions.ActionError("The system service is stopped with systemctl (or by removing remote access).")
    if p.get("stop_servers") is True:
        host.service.stop_all_and_quit()
        return True
    if not host.all_stopped():
        return False
    host.service.quit()
    return True


CODE_ID = code_id()


def _log_to_file():
    """Send the service's output to ~/.cache/mc-server-manager/service.log (started afresh when
    it gets big)."""
    d = os.path.join(GLib.get_user_cache_dir(), "mc-server-manager")
    os.makedirs(d, mode=0o700, exist_ok=True)
    path = os.path.join(d, "service.log")
    try:
        if os.path.getsize(path) > LOG_MAX:
            os.replace(path, path + ".old")
    except OSError:
        pass
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    os.close(fd)
    devnull = os.open(os.devnull, os.O_RDONLY)
    os.dup2(devnull, 0)
    os.close(devnull)
    sys.stdout = os.fdopen(1, "w", buffering=1)
    sys.stderr = os.fdopen(2, "w", buffering=1)


def main():
    """Start the service (--check: only show that it can start, for the set-up)."""
    if "--check" in sys.argv:
        print("service ok", CODE_ID, flush=True)
        return 0
    if "--foreground" not in sys.argv and not SYSTEM:
        _log_to_file()
    print(time.strftime("%Y-%m-%d %H:%M:%S"), flush=True)
    os.umask(0o022)
    Service().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
