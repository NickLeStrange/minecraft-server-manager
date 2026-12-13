# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The web portal's server side, run inside the system service.

Caddy is the only thing on the network: it answers browsers over HTTPS and passes requests on to
this, over a Unix socket that only Caddy's group (mcsm-portal) can open. Nothing here listens on
the network itself.

What a browser can do:
  GET  /                    the portal page (and /static/…, /help/… for its files and the guide)
  POST /api/login           step 1: name and password
  POST /api/login/code      step 2: the authenticator app's code
  POST /api/login/enroll    step 2 for a user without an authenticator yet: set it up
  POST /api/logout
  POST /api/call            run an action ({"id", "call", "params"}), as the signed-in user
  GET  /api/events          the live events (Server-Sent Events), starting with a snapshot
  POST /api/upload          a pack file to add (the body is the file), then packs.import it

Security: the session cookie is random, HttpOnly, Secure and SameSite=Strict, and only its hash
is kept here. Sessions end after 30 idle minutes or 12 hours. Every POST must be JSON (or an
upload) with an X-MCSM header and an Origin matching the site, so other sites can't make a
browser do things. Sign-in attempts are limited per address, and password checks are limited to
a few at a time (each one uses 128 MiB). At most MAX_ACTIVE requests are handled at once
(MAX_PER_IP from one address) and a request's JSON must arrive within BODY_TIME seconds, so
nobody can tie up the service. Uploads not added within a few hours, or whose browser signed
out, are removed. The user's permissions are checked by the actions themselves, on every call,
so the portal can never do more than the user may; passwords (RCON's…) and folder paths on this
computer are never sent to the portal.
"""

import grp
import hashlib
import json
import mimetypes
import os
import queue
import re
import secrets
import shutil
import socket
import socketserver
import threading
import time
from html import escape as html_escape
from http.server import BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlsplit

from gi.repository import GLib

import actions
import qr
import totp
import users as U
import version

HERE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(HERE, "portal")
DOCS = os.path.join(HERE, "docs")
GROUP = "mcsm-portal"
CONFIG = "/etc/mc-server-manager/portal.json"
# "__Host-": the browser only accepts these cookies from this exact site, over HTTPS, for the
# whole site (no other machine on the network can plant one)
COOKIE = "__Host-mcsm_session"
PRE_COOKIE = "__Host-mcsm_signin"

IDLE = 30 * 60
MAX_AGE = 12 * 3600
PRE_AGE = 5 * 60
MAX_BODY = 1024 * 1024
MAX_UPLOAD = 1024 * 1024 * 1024
MAX_STREAMS = 4                 # event streams per session
MAX_SESSIONS = 200
MAX_ACTIVE = 128                # requests handled at once (each has a thread); more get "busy"
MAX_PER_IP = 32                 # requests from one address at once
BODY_TIME = 20                  # seconds to send a request's JSON
UPLOAD_AGE = 3 * 3600           # an upload not added within this long is removed
CALL_TIMEOUT = 2 * 3600         # a long job (a big restore) can take this long
# Actions the portal never runs (the desktop app's own business)
NOT_FROM_PORTAL = {"service.stop", "service.identify", "server.note"}

HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                               "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; "
                               "object-src 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=()",
}


def read_config():
    """The portal settings the set-up wrote ({"enabled": bool, "port": int, ...}), or {}."""
    try:
        with open(CONFIG) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def docs_csp(html):
    """The security policy for the user guide: like the portal's, but allowing exactly the
    guide's own inline style and script blocks (by their hashes) and style attributes."""
    import base64
    text = html.decode("utf-8", "replace")
    hashes = {}
    for tag in ("script", "style"):
        hashes[tag] = " ".join(
            "'sha256-" + base64.b64encode(hashlib.sha256(m.encode()).digest()).decode() + "'"
            for m in re.findall(rf"<{tag}>(.*?)</{tag}>", text, re.S))
    return (f"default-src 'self'; img-src 'self' data:; style-src 'self' {hashes['style']}; "
            f"style-src-attr 'unsafe-inline'; script-src 'self' {hashes['script']}; connect-src 'self'; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; object-src 'none'")


_VERSION = None


def static_version():
    """A short fingerprint of the portal's own files."""
    global _VERSION
    if _VERSION is None:
        h = hashlib.sha256()
        for name in sorted(os.listdir(STATIC)):
            with open(os.path.join(STATIC, name), "rb") as f:
                h.update(name.encode() + b"\0" + f.read())
        _VERSION = h.hexdigest()[:12]
    return _VERSION


def on_main(fn, timeout=30):
    """Run fn() on the main loop (where the Host lives) and return its result."""
    box = {}
    done = threading.Event()

    def run():
        """On the main loop."""
        try:
            box["v"] = fn()
        except Exception as e:  # noqa: BLE001 - handed back to the caller
            box["e"] = e
        done.set()
        return False
    GLib.idle_add(run)
    if not done.wait(timeout):
        raise TimeoutError("The service is busy.")
    if "e" in box:
        raise box["e"]
    return box["v"]


def _hash(token):
    """What's kept of a cookie's token (so the session list can't be used to sign in)."""
    return hashlib.sha256(token.encode()).hexdigest()


class WebSession:
    """One signed-in browser."""

    def __init__(self, session, ip):
        """session: the actions.Session for the user."""
        self.session = session
        self.ip = ip
        self.created = self.last = time.time()
        self.streams = []           # queues of the open event streams
        self.lock = threading.Lock()

    def expired(self, now=None):
        """True once it's been idle too long, or open too long."""
        now = now or time.time()
        return now - self.last > IDLE or now - self.created > MAX_AGE or self.session.revoked

    def push(self, ev):
        """Send an event to this browser's open streams."""
        with self.lock:
            for q in list(self.streams):
                try:
                    q.put_nowait(ev)
                except queue.Full:
                    self.streams.remove(q)
                    _poison(q)


def _poison(q):
    """Tell a stream's writer to stop (its queue is full: the browser isn't keeping up)."""
    try:
        while True:
            q.get_nowait()
    except queue.Empty:
        pass
    q.put_nowait(None)


class Portal:
    """The sessions, the sign-ins in progress and the socket server."""

    def __init__(self, host, path):
        """host: the actions.Host; path: the socket to listen on."""
        self.host = host
        self.path = path
        self.sessions = {}          # token hash -> WebSession
        self.pending = {}           # sign-in token hash -> {"name", "epoch", "t", "ip", "tries", "secret"}
        self.lock = threading.Lock()
        self.ip_limit = U.RateLimit(10, 60)
        self.name_limit = U.RateLimit(20, 600)
        self.hashing = threading.BoundedSemaphore(2)
        self.active = {}            # IP address -> requests being handled
        self.uploading = set()      # incoming folders being written to
        self.server = None

    # ---- the socket ----------------------------------------------------------------
    def start(self):
        """Listen on the socket (in its own folder, readable by Caddy's group only)."""
        folder = os.path.dirname(self.path)
        os.makedirs(folder, exist_ok=True)
        try:
            gid = grp.getgrnam(GROUP).gr_gid
        except KeyError:
            raise RuntimeError(f"The {GROUP} group is missing; update remote access.") from None
        os.chown(folder, -1, gid)
        os.chmod(folder, 0o750)
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        portal = self

        class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
            """One thread per request."""
            daemon_threads = True
            request_queue_size = 64

            slots = threading.BoundedSemaphore(MAX_ACTIVE)

            def get_request(self):
                """Accept, with a time limit on slow requests."""
                sock, addr = super().get_request()
                sock.settimeout(60)
                return sock, addr

            def process_request(self, request, client_address):
                """Start a thread for the request, unless too many are being handled already
                (then it's told the portal is busy, so nobody can tie up every thread)."""
                if not self.slots.acquire(blocking=False):
                    try:
                        request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\n"
                                        b"Connection: close\r\n\r\n")
                    except OSError:
                        pass
                    self.shutdown_request(request)
                    return
                try:
                    super().process_request(request, client_address)
                except BaseException:
                    self.slots.release()
                    raise

            def process_request_thread(self, request, client_address):
                """Handle it, then free its place."""
                try:
                    super().process_request_thread(request, client_address)
                finally:
                    self.slots.release()

            def handle_error(self, request, client_address):
                """A browser that went away isn't worth a traceback in the log."""
                import sys
                if not isinstance(sys.exc_info()[1], OSError):
                    super().handle_error(request, client_address)

        old = os.umask(0o117)
        try:
            self.server = Server(self.path, Handler)
        finally:
            os.umask(old)
        os.chown(self.path, -1, gid)
        os.chmod(self.path, 0o660)
        self.server.portal = portal
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self._clear_uploads(everything=True)
        GLib.timeout_add_seconds(60, self._sweep)
        print(f"Web portal listening on {self.path}", flush=True)

    def stop(self):
        """Stop listening and sign everyone out."""
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        try:
            os.unlink(self.path)
        except OSError:
            pass
        with self.lock:
            for ws in self.sessions.values():
                ws.push({"ev": "signed_out"})
            self.sessions.clear()
            self.pending.clear()

    def _sweep(self):
        """Every minute: forget expired sessions and sign-ins."""
        now = time.time()
        with self.lock:
            for k, ws in list(self.sessions.items()):
                if ws.expired(now):
                    ws.push({"ev": "signed_out"})
                    del self.sessions[k]
            for k, p in list(self.pending.items()):
                if now - p["t"] > PRE_AGE:
                    del self.pending[k]
        self._clear_uploads()
        return self.server is not None

    def _clear_uploads(self, everything=False):
        """Remove uploaded files that were never added: those of browsers no longer signed in,
        and any older than UPLOAD_AGE (everything=True: all of them, when the portal starts)."""
        spool = actions.SPOOL
        if not spool:
            return
        with self.lock:
            live = {actions.upload_prefix(ws.session) for ws in self.sessions.values()}
            busy = set(self.uploading)
        try:
            names = os.listdir(spool)
        except OSError:
            return
        old = []
        for n in names:
            path = os.path.join(spool, n)
            if not n.startswith("web-") or path in busy:
                continue
            try:
                age = time.time() - os.lstat(path).st_mtime
            except OSError:
                continue
            if everything or age > UPLOAD_AGE or not any(n.startswith(p) for p in live):
                old.append(path)
        if old:
            threading.Thread(target=lambda: [shutil.rmtree(p, ignore_errors=True) for p in old],
                             daemon=True).start()

    # ---- events --------------------------------------------------------------------
    def broadcast(self, ev):
        """Main loop: pass a Host event to every signed-in browser allowed to see it."""
        with self.lock:
            sessions = list(self.sessions.values())
        for ws in sessions:
            if ws.streams:
                out = actions.event_for(ws.session, ev)
                if out is not None:
                    ws.push(out)

    # ---- signing in ----------------------------------------------------------------
    def session_for(self, token):
        """The WebSession for a cookie token, or None (and it's refreshed: still in use)."""
        if not token:
            return None
        with self.lock:
            ws = self.sessions.get(_hash(token))
            if ws is None:
                return None
            if ws.expired():
                del self.sessions[_hash(token)]
                return None
            ws.last = time.time()
            return ws

    def new_session(self, name, ip):
        """Sign a user in: a new WebSession and its cookie token."""
        rec = self.host.users.get(name)
        s = actions.user_session(name, rec)
        s.name = name
        s.ip = ip
        token = secrets.token_urlsafe(32)
        with self.lock:
            if len(self.sessions) >= MAX_SESSIONS:
                oldest = min(self.sessions, key=lambda k: self.sessions[k].last)
                del self.sessions[oldest]
            self.sessions[_hash(token)] = WebSession(s, ip)
        return token

    def end_session(self, token):
        """Sign a browser out."""
        with self.lock:
            ws = self.sessions.pop(_hash(token or ""), None)
        if ws:
            ws.push({"ev": "signed_out"})
        return ws

    def alive(self, ws):
        """True if a WebSession is still signed in, and the user may still use it (their
        account wasn't removed, turned off or given a new password; permissions are brought up
        to date)."""
        with self.lock:
            if ws not in self.sessions.values() or ws.expired():
                return False
        try:
            return on_main(lambda: self.host._refresh(ws.session))
        except TimeoutError:
            return True

    def end_user(self, name):
        """Sign a user out everywhere."""
        with self.lock:
            for k, ws in list(self.sessions.items()):
                if ws.session.user == name:
                    ws.push({"ev": "signed_out"})
                    del self.sessions[k]


class Reject(Exception):
    """Answer with an HTTP error: Reject(status, message)."""


class Handler(BaseHTTPRequestHandler):
    """One request from Caddy."""

    server_version = "mcsm"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # ---- plumbing ------------------------------------------------------------------
    @property
    def portal(self):
        """The Portal this server belongs to."""
        return self.server.portal

    def send_error(self, code, message=None, explain=None):
        """Errors found while reading the request: answered like the portal's own (with its
        security headers, and no server details)."""
        self.close_connection = True
        try:
            self.send(code, {"error": message or "Bad request."})
        except OSError:
            pass

    def log_message(self, fmt, *args):
        """Keep the service's log quiet (the activity log records what matters)."""

    def address_string(self):
        """The browser's address, as Caddy saw it."""
        return self.ip

    @property
    def ip(self):
        """The browser's IP address (from Caddy, the only one who can connect here)."""
        v = self.headers.get("X-Real-IP", "")
        return v if re.fullmatch(r"[0-9a-fA-F.:]{2,45}", v) else "unknown"

    def cookie(self, name):
        """A cookie's value, or None."""
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name and re.fullmatch(r"[A-Za-z0-9_-]{20,100}", v):
                return v
        return None

    def send(self, status, body=b"", ctype="application/json", headers=None, cache=False):
        """Answer, with the security headers (headers may replace one of them)."""
        if isinstance(body, (dict, list)):
            body = json.dumps(body).encode()
        elif isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        own = {k for k, _ in (headers or [])}
        for k, v in HEADERS.items():
            if k not in own:
                self.send_header(k, v)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "private, max-age=300" if cache else "no-store")
        for k, v in (headers or []):
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def set_cookie(self, name, value, max_age):
        """A Set-Cookie header (value None: delete the cookie)."""
        if value is None:
            return ("Set-Cookie", f"{name}=; Path=/; Max-Age=0; HttpOnly; Secure; SameSite=Strict")
        return ("Set-Cookie", f"{name}={value}; Path=/; Max-Age={max_age}; HttpOnly; Secure; SameSite=Strict")

    def check_post(self, upload=False):
        """Refuse a POST another site could have made a browser send."""
        if self.headers.get("X-MCSM") != "1":
            raise Reject(403, "Missing request header.")
        origin, host = self.headers.get("Origin"), self.headers.get("Host")
        if not origin or not host or urlsplit(origin).netloc != host:
            raise Reject(403, "This request came from another site.")
        ctype = self.headers.get("Content-Type", "")
        if not upload and not ctype.startswith("application/json"):
            raise Reject(415, "Send JSON.")

    def body_json(self):
        """The request body, as a JSON object (it must arrive within BODY_TIME seconds, so a
        slow sender can't hold a thread for long)."""
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise Reject(400, "Bad length.") from None
        if n < 0 or n > MAX_BODY:
            raise Reject(413, "Too much data.")
        end = time.monotonic() + BODY_TIME
        parts, left = [], n
        while left:
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise Reject(408, "That took too long to send.")
            self.connection.settimeout(remaining)
            try:
                chunk = self.rfile.read1(min(left, 65536))
            except socket.timeout:
                raise Reject(408, "That took too long to send.") from None
            if not chunk:
                raise Reject(400, "The request was cut short.")
            parts.append(chunk)
            left -= len(chunk)
        self.connection.settimeout(60)
        raw = b"".join(parts)
        self._body_read = True
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            raise Reject(400, "Bad JSON.") from None
        if not isinstance(data, dict):
            raise Reject(400, "Bad request.")
        return data

    def need_session(self):
        """The signed-in WebSession (Reject 401 if not signed in)."""
        ws = self.portal.session_for(self.cookie(COOKIE))
        if ws is None:
            raise Reject(401, "Sign in first.")
        ws.session.ip = self.ip
        return ws

    # ---- routing ---------------------------------------------------------------------
    def do_GET(self):
        """Pages, files and the event stream."""
        self._route({"/api/events": self.events})

    def do_HEAD(self):
        """Like GET, without the body."""
        self.do_GET()

    def do_POST(self):
        """The API."""
        self._route({"/api/login": self.login, "/api/login/code": self.login_code,
                     "/api/login/enroll": self.login_enroll, "/api/logout": self.logout,
                     "/api/call": self.call, "/api/upload": self.upload}, post=True)

    def _route(self, routes, post=False):
        """Find the handler for the path and run it, turning Reject into an error answer."""
        path = urlsplit(self.path).path
        self._body_read = False
        ip = self.ip
        portal = self.portal
        with portal.lock:
            busy = portal.active.get(ip, 0)
            portal.active[ip] = busy + 1
        try:
            if busy >= MAX_PER_IP:
                raise Reject(429, "Too many requests at once. Wait a moment.")
            fn = routes.get(path)
            if fn is None:
                if post:
                    raise Reject(404, "Not found.")
                return self.static(path)
            fn()
            if post and not self._body_read:
                self.close_connection = True    # its body is still in the stream: start afresh
        except Reject as e:
            status, msg = e.args
            self.close_connection = True
            self.send(status, {"error": msg})
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            self.close_connection = True
        except Exception:  # noqa: BLE001 - a bug must not stop the portal
            import traceback
            traceback.print_exc()
            self.close_connection = True
            try:
                self.send(500, {"error": "Something went wrong. The service's log has the details."})
            except OSError:
                pass
        finally:
            with portal.lock:
                if portal.active.get(ip, 0) <= 1:
                    portal.active.pop(ip, None)
                else:
                    portal.active[ip] -= 1

    # ---- files -------------------------------------------------------------------------
    def static(self, path):
        """The portal page and its files, and the user guide."""
        if path in ("/", "/index.html"):
            return self.index()
        for prefix, root in (("/static/", STATIC), ("/help/", DOCS)):
            if path.startswith(prefix):
                rel = path[len(prefix):] or "index.html"
                if not re.fullmatch(r"[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*\.[a-z0-9]{2,5}", rel):
                    raise Reject(404, "Not found.")
                return self.file(os.path.join(root, rel), cache=True)
        if path == "/help":
            return self.send(301, b"", headers=[("Location", "/help/")])
        if path in ("/license", "/LICENSE"):    # the guide links ../LICENSE from /help/
            return self.license()
        raise Reject(404, "Not found.")

    def index(self):
        """The portal page, its script and style named with their version (so a browser never
        mixes a cached old script with a new page after an update)."""
        try:
            with open(os.path.join(STATIC, "index.html"), "rb") as f:
                page = f.read()
        except OSError:
            raise Reject(404, "Not found.") from None
        v = static_version().encode()
        for name in (b"app.js", b"app.css"):
            page = page.replace(b'"/static/' + name + b'"', b'"/static/' + name + b"?v=" + v + b'"')
        # the footer's link to this version's source code (AGPL section 13)
        page = page.replace(b'href="/source"', b'href="' + html_escape(version.source_url()).encode() + b'"')
        self.send(200, page, "text/html; charset=utf-8")

    def license(self):
        """The app's license (GNU AGPL v3 or later), as plain text. Anyone may read it."""
        text = version.license_text()
        if not text:
            raise Reject(404, "Not found.")
        self.send(200, text.encode(), "text/plain; charset=utf-8", cache=True)

    def file(self, full, cache=False):
        """Send a file from the app's own folders."""
        real = os.path.realpath(full)
        if not (real.startswith(os.path.realpath(STATIC) + os.sep) or real.startswith(os.path.realpath(DOCS) + os.sep)):
            raise Reject(404, "Not found.")
        try:
            with open(real, "rb") as f:
                data = f.read()
        except OSError:
            raise Reject(404, "Not found.") from None
        ctype = mimetypes.guess_type(real)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript",):
            ctype += "; charset=utf-8"
        extra = []
        if real.startswith(os.path.realpath(DOCS) + os.sep) and real.endswith(".html"):
            extra = [("Content-Security-Policy", docs_csp(data))]
        self.send(200, data, ctype, headers=extra, cache=cache)

    # ---- signing in ---------------------------------------------------------------------
    def login(self):
        """Step 1: name and password."""
        self.check_post()
        p = self.body_json()
        name, password = p.get("name"), p.get("password")
        if not isinstance(name, str) or not isinstance(password, str) or len(password) > U.MAX_PASSWORD:
            raise Reject(400, "Enter your user name and password.")
        name = name.strip()[:64]
        portal = self.portal
        if not portal.ip_limit.allow(self.ip) or not portal.name_limit.allow(name.lower()):
            raise Reject(429, "Too many tries. Wait a minute and try again.")
        if not portal.hashing.acquire(timeout=20):
            raise Reject(503, "The portal is busy. Try again in a moment.")
        try:
            rec = portal.host.users.check_password(name, password)
        finally:
            portal.hashing.release()
        if rec is None:
            portal.host.audit.add(name if U.NAME_RE.fullmatch(name) else "?", "login.failed",
                                  params={"step": "password"}, ok=False, error="Wrong name or password, "
                                  "or locked out", ip=self.ip)
            raise Reject(401, "That user name and password don't match, or the account is locked for a while.")
        token = secrets.token_urlsafe(32)
        pend = {"name": name, "epoch": rec["epoch"], "t": time.time(), "ip": self.ip, "tries": 0}
        answer = {"next": "code"}
        if not rec.get("totp"):
            pend["secret"] = totp.new_secret()
            uri = totp.uri(pend["secret"], name)
            answer = {"next": "enroll", "secret": pend["secret"], "qr": qr.to_svg(qr.encode(uri), scale=4)}
        with portal.lock:
            portal.pending[_hash(token)] = pend
        self.send(200, answer, headers=[self.set_cookie(PRE_COOKIE, token, PRE_AGE)])

    def _pending(self):
        """The sign-in in progress (Reject if none, or it's too old)."""
        token = self.cookie(PRE_COOKIE)
        with self.portal.lock:
            pend = self.portal.pending.get(_hash(token or ""))
        if pend is None or time.time() - pend["t"] > PRE_AGE or pend["ip"] != self.ip:
            raise Reject(401, "Start again: enter your user name and password.")
        rec = self.portal.host.users.get(pend["name"])
        if rec is None or rec["epoch"] != pend["epoch"]:
            raise Reject(401, "Start again: enter your user name and password.")
        return token, pend

    def _code_done(self, token, pend, ok, what):
        """After step 2: sign in, or count the wrong code."""
        portal = self.portal
        if not ok:
            pend["tries"] += 1
            if pend["tries"] >= 3:
                with portal.lock:
                    portal.pending.pop(_hash(token), None)
            portal.host.audit.add(pend["name"], "login.failed", params={"step": what}, ok=False,
                                  error="Wrong code", ip=self.ip)
            raise Reject(401, "That code isn't right. Check your phone's clock is correct, and use the newest code.")
        with portal.lock:
            portal.pending.pop(_hash(token), None)
        session = portal.new_session(pend["name"], self.ip)
        portal.host.audit.add(pend["name"], "login", params={"step": what}, ip=self.ip)
        self.send(200, {"ok": True}, headers=[self.set_cookie(COOKIE, session, MAX_AGE),
                                              self.set_cookie(PRE_COOKIE, None, 0)])

    def login_code(self):
        """Step 2: the authenticator code."""
        self.check_post()
        p = self.body_json()
        token, pend = self._pending()
        if "secret" in pend:
            raise Reject(400, "Set up your authenticator app first.")
        self._code_done(token, pend, self.portal.host.users.check_code(pend["name"], p.get("code", "")), "code")

    def login_enroll(self):
        """Step 2 for a new user: the code from the app they just set up."""
        self.check_post()
        p = self.body_json()
        token, pend = self._pending()
        if "secret" not in pend:
            raise Reject(400, "Your authenticator app is already set up.")
        ok = self.portal.host.users.enroll(pend["name"], pend["secret"], p.get("code", ""))
        self._code_done(token, pend, ok, "enroll")

    def logout(self):
        """Sign out."""
        self.check_post()
        self.body_json()
        ws = self.portal.end_session(self.cookie(COOKIE))
        if ws:
            self.portal.host.audit.add(ws.session.name, "logout", ip=self.ip)
        self.send(200, {"ok": True}, headers=[self.set_cookie(COOKIE, None, 0)])

    # ---- actions -----------------------------------------------------------------------
    def call(self):
        """Run an action as the signed-in user; progress goes to their event streams."""
        self.check_post()
        ws = self.need_session()
        p = self.body_json()
        name, params, rid = p.get("call"), p.get("params", {}), p.get("id")
        if not isinstance(name, str) or name in NOT_FROM_PORTAL or not isinstance(params, dict):
            raise Reject(400, "That can't be done from the portal.")
        if not isinstance(rid, (int, str)) or len(str(rid)) > 40:
            raise Reject(400, "Bad request id.")
        answer = {}
        done = threading.Event()

        def reply(ok, value):
            """The action's answer (on the main loop)."""
            answer.update(ok=ok, value=value)
            done.set()

        def progress(d, total, text=""):
            """A job's progress: to this browser's event streams."""
            ws.push({"ev": "progress", "call": rid, "data": [d, total, text]})

        GLib.idle_add(lambda: (self.portal.host.call(ws.session, name, params, reply, progress), False)[1])
        if not done.wait(CALL_TIMEOUT):
            raise Reject(504, "That's taking too long.")
        if answer["ok"]:
            self.send(200, {"ok": True, "value": answer["value"]})
        else:
            self.send(200, {"ok": False, "error": str(answer["value"])})

    def upload(self):
        """Receive one pack file into an incoming folder of this session's: a new one, or the
        one named by batch (from an earlier upload's answer, so several files can be added
        together). Answers its path and batch, for packs.import."""
        self.check_post(upload=True)
        ws = self.need_session()
        q = parse_qs(urlsplit(self.path).query)
        sid = (q.get("server") or [""])[0]
        if not ws.session.can("packs", sid):
            raise Reject(403, "You don't have permission to do that.")
        name = os.path.basename((q.get("name") or [""])[0]).strip()
        if not re.fullmatch(r"[^/\x00-\x1f]{1,120}", name) or name.startswith("."):
            raise Reject(400, "Bad file name.")
        if not name.lower().endswith((".zip", ".mcpack", ".mcaddon", ".mcworld", ".jar")):
            raise Reject(400, "Packs are .zip, .jar, .mcpack or .mcaddon files.")
        try:
            n = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            n = -1
        if n <= 0 or n > MAX_UPLOAD:
            raise Reject(413, "The file is too big (at most 1 GB).")
        spool = actions.SPOOL
        if not spool:
            raise Reject(400, "Adding packs needs remote access to be set up.")
        prefix = actions.upload_prefix(ws.session)
        batch = (q.get("batch") or [""])[0]
        if batch:
            folder = os.path.join(spool, batch)
            if not re.fullmatch(re.escape(prefix) + r"[0-9a-f]{12}", batch) or not os.path.isdir(folder) \
                    or os.path.islink(folder):
                raise Reject(400, "That upload has expired. Choose the files again.")
            made = False
        else:
            batch = prefix + secrets.token_hex(6)
            folder = os.path.join(spool, batch)
            os.makedirs(folder, mode=0o700)
            made = True
        dest = os.path.join(folder, name)
        with self.portal.lock:
            self.portal.uploading.add(folder)
        try:
            with open(dest, "xb") as f:
                left = n
                while left:
                    chunk = self.rfile.read(min(left, 1 << 20))
                    if not chunk:
                        raise Reject(400, "The upload was cut short.")
                    f.write(chunk)
                    left -= len(chunk)
        except FileExistsError:
            raise Reject(400, "Two of the files have the same name.") from None
        except BaseException:
            if made:
                shutil.rmtree(folder, ignore_errors=True)
            else:
                try:
                    os.remove(dest)
                except OSError:
                    pass
            raise
        finally:
            with self.portal.lock:
                self.portal.uploading.discard(folder)
        self._body_read = True
        self.send(200, {"ok": True, "path": dest, "batch": batch})

    # ---- live events ---------------------------------------------------------------------
    def events(self):
        """Server-Sent Events: a snapshot (what hello gives), then every event as it happens.
        A ": ping" comment every 15 seconds keeps the connection open and notices sign-outs."""
        ws = self.need_session()
        q = queue.Queue(5000)
        with ws.lock:
            if len(ws.streams) >= MAX_STREAMS:
                _poison(ws.streams.pop(0))
            ws.streams.append(q)
        try:
            box = {}

            def hello():
                """On the main loop: the snapshot, taken before any later event is queued."""
                self.portal.host.call(ws.session, "hello", {}, lambda ok, v: box.update(ok=ok, v=v), None)
            on_main(hello)
            if not box.get("ok"):
                raise Reject(401, str(box.get("v")))
            snap = dict(box["v"], ev="snapshot", account=self._account(ws), portal_version=static_version())
            self.send_response(200)
            for k, v in HEADERS.items():
                self.send_header(k, v)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            self.connection.settimeout(30)
            self._sse(snap)
            while True:
                try:
                    ev = q.get(timeout=15)
                except queue.Empty:
                    if not self.portal.alive(ws):
                        self._sse({"ev": "signed_out"})
                        return
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                    continue
                if ev is None:
                    return
                self._sse(ev)
                if ev.get("ev") == "signed_out":
                    return
        finally:
            with ws.lock:
                if q in ws.streams:
                    ws.streams.remove(q)

    def _sse(self, ev):
        """Write one event."""
        self.wfile.write(b"data: " + json.dumps(ev, separators=(",", ":"), default=str).encode() + b"\n\n")
        self.wfile.flush()

    @staticmethod
    def _account(ws):
        """What the signed-in user sees about themselves."""
        s = ws.session
        return {"name": s.user, "perms": sorted(s.perms), "servers": None if s.servers is None else sorted(s.servers),
                "commands": None if s.commands is None else sorted(s.commands), "idle": IDLE}

