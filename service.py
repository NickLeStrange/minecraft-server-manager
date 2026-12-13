#!/usr/bin/env python3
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
"""

import fcntl
import glob
import hashlib
import json
import os
import queue
import socket
import stat
import struct
import sys
import threading
import time

from gi.repository import GLib

import actions

PROTOCOL = 1                    # bumped when the app and the service stop understanding each other
MAX_LINE = 4 * 1024 * 1024      # longest request accepted (bytes)
MAX_QUEUE = 20000               # messages waiting for a slow window before it is cut off
IDLE_EXIT = 600                 # seconds with nothing to do before the service quits
LOG_MAX = 5 * 1024 * 1024


def code_id():
    """A fingerprint of the app's code. The app compares it with the running service's, so a
    service left running from before an update is replaced by the new one."""
    h = hashlib.sha256()
    for f in sorted(glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)), "*.py"))):
        with open(f, "rb") as fh:
            h.update(os.path.basename(f).encode() + b"\0" + fh.read())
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


def socket_path():
    """Where the service listens."""
    return os.path.join(runtime_dir(), "service.sock")


def peer_uid(sock):
    """The user id of the program at the other end of a Unix socket."""
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


class Connection:
    """One connected window: a reader thread, a writer thread and its session."""

    def __init__(self, service, sock):
        """sock: the accepted socket. Messages are read on a thread and handled on the main loop.
        """
        self.service = service
        self.sock = sock
        self.session = actions.owner_session("desktop")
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
        d = runtime_dir()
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
        self.host = actions.Host(self.broadcast)
        self.host.service = self
        path = socket_path()
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o177)
        try:
            self.sock.bind(path)
        finally:
            os.umask(old)
        self.sock.listen(16)
        threading.Thread(target=self._accept, daemon=True).start()
        GLib.timeout_add_seconds(15, self._check_idle)
        print(f"Service started (pid {os.getpid()}), listening on {path}", flush=True)

    def _accept(self):
        """Accept thread: take connections from this user only."""
        while True:
            try:
                s, _ = self.sock.accept()
            except OSError:
                return
            try:
                if peer_uid(s) != os.getuid():
                    s.close()
                    continue
            except OSError:
                s.close()
                continue
            GLib.idle_add(self._add, s)

    def _add(self, s):
        """Main loop: start serving a new connection."""
        self.conns.append(Connection(self, s))
        return False

    def gone(self, conn):
        """A window hung up."""
        if conn in self.conns:
            self.conns.remove(conn)
            self.idle_since = time.monotonic()

    def broadcast(self, ev):
        """Send an event to every window allowed to see it."""
        sid = ev.get("id") if ev.get("ev") in ("server", "cfg", "stats", "notice") else None
        for c in list(self.conns):
            if sid is None or c.session.can("view", sid):
                if ev.get("ev") == "tick" and c.session.servers is not None:
                    c.send(dict(ev, sched={k: v for k, v in ev["sched"].items() if k in c.session.servers}))
                else:
                    c.send(ev)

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
    return {"protocol": PROTOCOL, "session": ctx.session.id, "pid": os.getpid(), "code": CODE_ID}


@actions.action("service.stop", actions.LOCAL, server=False)
def _service_stop(host, _c, p, _ctx):
    """Quit the service. stop_servers=True stops the running servers first; otherwise the
    service only quits when nothing runs (returns False if something does)."""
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
    """Start the service."""
    if "--foreground" not in sys.argv:
        _log_to_file()
    print(time.strftime("%Y-%m-%d %H:%M:%S"), flush=True)
    os.umask(0o022)
    Service().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
