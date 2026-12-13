# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Security tests: the protections the app relies on, checked against the real code.

A real web portal is started on a Unix socket in a temporary folder, with its own throwaway
servers, users and settings (nothing on this computer is touched, and nothing listens on the
network). Requests go to it the way Caddy passes them on. The rest checks the building blocks
directly: permissions, what portal users can see, pack archives, the certificate copy, passwords,
authenticator codes and the activity log.

Run with the other tests: MCSM_USER_SERVICE=1 python3 -m unittest discover tests
"""

import contextlib
import grp
import http.client
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import ExitStack

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("MCSM_USER_SERVICE", "1")

from gi.repository import GLib  # noqa: E402

import actions  # noqa: E402
import core  # noqa: E402
import packs  # noqa: E402
import portal  # noqa: E402
import system  # noqa: E402
import totp  # noqa: E402
import users as U  # noqa: E402
import version  # noqa: E402

PW = "correct horse battery staple"
RCON_SECRET = "rcon-secret-4fd9a1"
HOST = "portal.test"
ORIGIN = "https://" + HOST
GENERIC = "Something went wrong. The service's log has the details."

S = {}          # what setUpModule made: the portal, host, folders, users' secrets and cookies


# --------------------------------------------------------------------------
# A portal on throwaway data
# --------------------------------------------------------------------------

def setUpModule():
    d = tempfile.mkdtemp(prefix="mcsm-sec-")
    S["dir"] = d
    S["saved"] = (core.CONFIG_DIR, core.CONFIG_FILE, actions.SYSTEM, actions.SPOOL,
                  actions.SYSTEM_DATA, portal.GROUP)
    core.CONFIG_DIR = os.path.join(d, "config")
    core.CONFIG_FILE = os.path.join(core.CONFIG_DIR, "servers.json")
    actions.SYSTEM, actions.SYSTEM_DATA = True, d
    actions.SPOOL = os.path.join(d, "incoming")
    os.makedirs(actions.SPOOL)
    portal.GROUP = grp.getgrgid(os.getgid()).gr_name
    servers = []
    for sid in ("s1", "s2"):
        sd = os.path.join(d, "srv", sid)
        os.makedirs(sd)
        with open(os.path.join(sd, "server.properties"), "w") as f:
            f.write(f"motd=Test {sid}\nlevel-name=world\nenable-rcon=false\nrcon.port=25575\n"
                    f"rcon.password={RCON_SECRET}\nmax-players=10\n")
        servers.append(core.new_server_cfg(sid, "Server " + sid, "java", sd))
    os.makedirs(core.CONFIG_DIR)
    with open(core.CONFIG_FILE, "w") as f:
        json.dump({"servers": servers, "templates": []}, f)
    S["host"] = host = actions.Host(lambda ev: S["portal"].broadcast(ev) if "portal" in S else None)
    S["portal"] = p = portal.Portal(host, os.path.join(d, "run", "portal.sock"))
    with contextlib.redirect_stdout(io.StringIO()):
        p.start()
    all_perms = sorted(actions.PERMS)
    people = {  # name: (perms, servers, commands, has an authenticator)
        "admin": (all_perms, None, None, True),
        "viewer": (["view"], ["s1"], None, True),
        "sayer": (["command", "view"], None, ["say"], True),
        "manager": (["power", "users", "view"], None, None, True),
        "twostep": (["view"], None, None, True),
        "reuse": (["view"], None, None, True),
        "locktest": (["view"], None, None, True),
        "leaver": (["view"], None, None, True),
        "fresh": (["view"], None, None, False),
    }
    S["secret"] = {}
    for name, (perms, srv, cmds, has_totp) in people.items():
        secret = totp.new_secret() if has_totp else None
        S["secret"][name] = secret
        host.users.create(name, PW, perms, srv, cmds, "tests", secret)
    S["cookie"] = {n: login(n, ip=f"10.0.1.{i}") for i, n in enumerate(("admin", "viewer", "sayer", "manager"))}


def tearDownModule():
    S["portal"].stop()
    (core.CONFIG_DIR, core.CONFIG_FILE, actions.SYSTEM, actions.SPOOL,
     actions.SYSTEM_DATA, portal.GROUP) = S["saved"]
    shutil.rmtree(S["dir"], ignore_errors=True)


def pumped(fn):
    """Run fn in a thread while this thread runs the main loop (the portal hands actions to
    it), and return fn's result."""
    box = {}

    def run():
        try:
            box["v"] = fn()
        except BaseException as e:  # noqa: BLE001 - handed back
            box["e"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    ctx = GLib.MainContext.default()
    end = time.monotonic() + 60
    while t.is_alive():
        if time.monotonic() > end:
            raise TimeoutError("The portal didn't answer.")
        while ctx.pending():
            ctx.iteration(False)
        time.sleep(0.002)
    if "e" in box:
        raise box["e"]
    return box["v"]


def read(path):
    """A file's text."""
    with open(path) as f:
        return f.read()


class Answer:
    """A response: status, headers (all Set-Cookie lines kept), body and its JSON."""

    def __init__(self, r):
        self.status = r.status
        self.headers = r.getheaders()
        self.body = r.read()

    def header(self, name):
        return next((v for k, v in self.headers if k.lower() == name.lower()), None)

    def cookies(self):
        return [v for k, v in self.headers if k.lower() == "set-cookie"]

    def cookie(self, name):
        for c in self.cookies():
            k, _, rest = c.partition("=")
            if k == name:
                return rest.split(";")[0]
        return None

    @property
    def json(self):
        return json.loads(self.body)


def req(method, path, body=None, cookies=None, ip="10.0.0.1", headers=None, raw=None):
    """One request to the portal, with what the portal's own page sends (unless headers
    replace it). body: a dict sent as JSON; raw: bytes sent as they are."""
    h = {"X-Real-IP": ip}
    if method == "POST":
        h.update({"X-MCSM": "1", "Origin": ORIGIN, "Content-Type": "application/json"})
    if cookies:
        h["Cookie"] = "; ".join(f"{k}={v}" for k, v in cookies.items())
    h.update(headers or {})
    h = {k: v for k, v in h.items() if v is not None}
    data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)

    head = f"{method} {path} HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\n"
    if data is not None:
        head += f"Content-Length: {len(data)}\r\n"
    head += "".join(f"{k}: {v}\r\n" for k, v in h.items()) + "\r\n"

    def go():
        # sent in one piece: the portal may answer (and close) before reading the body
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(30)
        try:
            s.connect(S["portal"].path)
            s.sendall(head.encode() + (data or b""))
            r = http.client.HTTPResponse(s, method=method)
            r.begin()
            return Answer(r)
        finally:
            s.close()
    return pumped(go)


def raw_exchange(data, wait=5):
    """Send raw bytes and read whatever comes back (for requests http.client won't make)."""
    def go():
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(wait)
        s.connect(S["portal"].path)
        try:
            s.sendall(data)
            out = b""
            with contextlib.suppress(socket.timeout, OSError):
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    out += chunk
            return out
        finally:
            s.close()
    return pumped(go)


def step1(name, password=PW, ip="10.0.0.1"):
    return req("POST", "/api/login", {"name": name, "password": password}, ip=ip)


def login(name, ip, offset=0):
    """Sign in (password, then the authenticator code); the session cookie."""
    a = step1(name, ip=ip)
    assert a.status == 200, (name, a.status, a.body)
    code = totp.code_at(S["secret"][name], totp.now_step() + offset)
    b = req("POST", "/api/login/code", {"code": code}, cookies={portal.PRE_COOKIE: a.cookie(portal.PRE_COOKIE)}, ip=ip)
    assert b.status == 200, (name, b.status, b.body)
    return b.cookie(portal.COOKIE)


def call(who, name, params=None, ip=None, **kw):
    """Run an action through the portal as a signed-in user; the JSON answer (and the status)."""
    a = req("POST", "/api/call", {"id": 1, "call": name, "params": params or {}},
            cookies={portal.COOKIE: S["cookie"][who] if isinstance(who, str) and who in S["cookie"] else who},
            ip=ip or "10.0.2.1", **kw)
    return a.status, (a.json if a.body else {})


# --------------------------------------------------------------------------
# The portal over HTTP
# --------------------------------------------------------------------------

class PortalHeaders(unittest.TestCase):
    """Every answer carries the security headers; the guide's script policy stays strict."""

    def test_security_headers(self):
        for path in ("/", "/static/app.js", "/nope", "/api/events"):
            with self.subTest(path=path):
                a = req("GET", path)
                csp = a.header("Content-Security-Policy") or ""
                self.assertIn("frame-ancestors 'none'", csp)
                self.assertIn("object-src 'none'", csp)
                self.assertNotIn("unsafe-inline", csp)
                self.assertNotIn("unsafe-eval", csp)
                self.assertEqual(a.header("X-Frame-Options"), "DENY")
                self.assertEqual(a.header("X-Content-Type-Options"), "nosniff")
                self.assertEqual(a.header("Referrer-Policy"), "no-referrer")
                self.assertNotIn("Python", a.header("Server") or "")

    def test_guide_scripts(self):
        a = req("GET", "/help/")
        self.assertEqual(a.status, 200)
        csp = a.header("Content-Security-Policy")
        script = next(p for p in csp.split(";") if p.strip().startswith("script-src"))
        self.assertNotIn("unsafe-inline", script, "the guide's scripts are allowed by hash only")
        self.assertNotIn("unsafe-eval", csp)

    def test_api_answers_not_cached(self):
        a = req("GET", "/api/events")
        self.assertEqual(a.header("Cache-Control"), "no-store")


class PortalFiles(unittest.TestCase):
    """Only the portal's own files and the guide can be fetched."""

    def test_no_way_out(self):
        for path in ("/static/../portal.py", "/static/..%2fportal.py", "/static/%2e%2e/portal.py",
                     "/help/../../../etc/passwd", "/help/img/../../portal.py", "/static/.hidden.js",
                     "/static//etc/passwd", "/static/app.js%00.css", "/portal.py", "/../portal.py",
                     "/help/..%2f..%2fportal.py", "/static/app.js/../../actions.py"):
            with self.subTest(path=path):
                a = req("GET", path)
                self.assertNotEqual(a.status, 200)
                self.assertNotIn(b"import ", a.body)
                self.assertNotIn(b"root:", a.body)
                self.assertNotIn(ROOT.encode(), a.body, "no folder paths in error answers")

    def test_second_layer(self):
        """Behind the name check, a file (or a link) whose real place is outside the portal's
        folders is never sent."""
        sent = []
        fake = type("H", (), {"send": lambda self, *a, **k: sent.append(a)})()
        for path in (os.path.join(portal.STATIC, os.pardir, "portal.py"), "/etc/passwd",
                     os.path.join(portal.DOCS, os.pardir, "actions.py")):
            with self.subTest(path=path):
                with self.assertRaises(portal.Reject):
                    portal.Handler.file(fake, path)
        self.assertEqual(sent, [])
        portal.Handler.file(fake, os.path.join(portal.STATIC, "icon.svg"))
        self.assertEqual(len(sent), 1)

    def test_license(self):
        """The license can be read by anyone, as plain text, and every page links to it and to
        this version's source code (AGPL section 13)."""
        for path in ("/license", "/LICENSE"):
            with self.subTest(path=path):
                a = req("GET", path)
                self.assertEqual(a.status, 200)
                self.assertTrue(a.header("Content-Type").startswith("text/plain"))
                self.assertIn(b"GNU AFFERO GENERAL PUBLIC LICENSE", a.body)
                self.assertIsNotNone(a.header("Content-Security-Policy"), "the usual security headers")
        for path in ("/license/", "/license/../portal.py", "/licenses", "/License"):
            with self.subTest(path=path):
                self.assertNotEqual(req("GET", path).status, 200)
        page = req("GET", "/").body.decode()
        self.assertIn('href="/license"', page)
        self.assertIn('href="' + version.source_url() + '"', page)
        self.assertNotIn('href="/source"', page, "the source link is filled in")

    def test_own_files_work(self):
        for path in ("/", "/static/app.js", "/static/icon.svg", "/help/", "/help/img/icon.svg"):
            with self.subTest(path=path):
                self.assertEqual(req("GET", path).status, 200)


class PortalSignIn(unittest.TestCase):
    """Signing in takes a password and an authenticator code, and is limited."""

    def test_api_needs_signing_in(self):
        self.assertEqual(req("POST", "/api/call", {"id": 1, "call": "hello", "params": {}}).status, 401)
        self.assertEqual(req("GET", "/api/events").status, 401)
        self.assertEqual(req("POST", "/api/upload?server=s1&name=a.zip", raw=b"x",
                             headers={"Content-Type": "application/zip"}).status, 401)
        # a made-up cookie doesn't help
        st, _ = call("A" * 43, "hello")
        self.assertEqual(st, 401)

    def test_cookie_flags(self):
        a = step1("twostep", ip="10.0.3.1")
        self.assertEqual(a.status, 200)
        for c in a.cookies():
            with self.subTest(cookie=c.split("=")[0]):
                self.assertTrue(c.startswith("__Host-"), "the browser keeps it to this exact site")
                for flag in ("HttpOnly", "Secure", "SameSite=Strict", "Path=/"):
                    self.assertIn(flag, c)
                self.assertNotIn("Domain=", c)

    def test_password_alone_is_not_enough(self):
        ip = "10.0.3.2"
        a = step1("twostep", ip=ip)
        pre = a.cookie(portal.PRE_COOKIE)
        self.assertEqual(a.json, {"next": "code"})
        st, _ = call(pre, "hello", ip=ip)
        self.assertEqual(st, 401, "the sign-in cookie isn't a session")
        good = totp.code_at(S["secret"]["twostep"], totp.now_step())
        wrong = str((int(good) + 1) % 10 ** 6).zfill(6)
        for _ in range(3):
            b = req("POST", "/api/login/code", {"code": wrong}, cookies={portal.PRE_COOKIE: pre}, ip=ip)
            self.assertEqual(b.status, 401)
            self.assertIsNone(b.cookie(portal.COOKIE))
        b = req("POST", "/api/login/code", {"code": good}, cookies={portal.PRE_COOKIE: pre}, ip=ip)
        self.assertEqual(b.status, 401, "after 3 wrong codes the sign-in starts again")
        # from another address, the sign-in in progress isn't usable either
        a = step1("twostep", ip=ip)
        b = req("POST", "/api/login/code", {"code": good}, cookies={portal.PRE_COOKIE: a.cookie(portal.PRE_COOKIE)},
                ip="10.0.3.99")
        self.assertEqual(b.status, 401)

    def test_code_cannot_be_used_twice(self):
        ip = "10.0.3.3"
        code = totp.code_at(S["secret"]["reuse"], totp.now_step())
        for expected in (200, 401):
            a = step1("reuse", ip=ip)
            b = req("POST", "/api/login/code", {"code": code}, cookies={portal.PRE_COOKIE: a.cookie(portal.PRE_COOKIE)}, ip=ip)
            self.assertEqual(b.status, expected)

    def test_first_sign_in_sets_up_the_authenticator(self):
        ip = "10.0.3.4"
        a = step1("fresh", ip=ip)
        self.assertEqual(a.json["next"], "enroll")
        secret, pre = a.json["secret"], a.cookie(portal.PRE_COOKIE)
        good = totp.code_at(secret, totp.now_step())
        wrong = str((int(good) + 1) % 10 ** 6).zfill(6)
        b = req("POST", "/api/login/enroll", {"code": wrong}, cookies={portal.PRE_COOKIE: pre}, ip=ip)
        self.assertEqual(b.status, 401)
        self.assertFalse(S["host"].users.get("fresh")["totp"])
        b = req("POST", "/api/login/enroll", {"code": good}, cookies={portal.PRE_COOKIE: pre}, ip=ip)
        self.assertEqual(b.status, 200)
        self.assertEqual(S["host"].users.get("fresh")["totp"], secret)

    def test_lockout(self):
        ip = "10.0.3.5"
        for _ in range(U.LOCK_AFTER):
            self.assertEqual(step1("locktest", "wrong password here", ip=ip).status, 401)
        a = step1("locktest", ip=ip)
        self.assertEqual(a.status, 401, "locked: even the right password is refused")
        self.assertTrue(S["host"].users.public("locktest")["locked"])

    def test_unknown_user_looks_the_same(self):
        a = step1("nobody-here", ip="10.0.3.6")
        b = step1("viewer", "wrong password here", ip="10.0.3.6")
        self.assertEqual((a.status, a.json), (b.status, b.json), "nobody can find out which names exist")

    def test_tries_per_address_are_limited(self):
        ip = "10.0.3.7"
        answers = [step1("nobody-at-all", "wrong password here", ip=ip).status for _ in range(11)]
        self.assertEqual(answers[:10], [401] * 10)
        self.assertEqual(answers[10], 429)

    def test_sign_out(self):
        ip = "10.0.3.8"
        cookie = login("leaver", ip)
        self.assertEqual(call(cookie, "hello", ip=ip)[0], 200)
        a = req("POST", "/api/logout", {}, cookies={portal.COOKIE: cookie}, ip=ip)
        self.assertEqual(a.status, 200)
        self.assertEqual(call(cookie, "hello", ip=ip)[0], 401)

    def test_sessions_kept_as_hashes(self):
        token = S["cookie"]["admin"]
        self.assertNotIn(token, S["portal"].sessions)
        self.assertIn(portal._hash(token), S["portal"].sessions)

    def test_idle_sessions_end(self):
        ws = portal.WebSession(actions.Session("x", {"view"}), "10.0.0.1")
        self.assertFalse(ws.expired())
        ws.last = time.time() - portal.IDLE - 1
        self.assertTrue(ws.expired())
        ws = portal.WebSession(actions.Session("x", {"view"}), "10.0.0.1")
        ws.created = time.time() - portal.MAX_AGE - 1
        self.assertTrue(ws.expired())


class PortalRequests(unittest.TestCase):
    """Other sites can't make a browser use the portal, and nobody can tie it up."""

    def test_other_sites_refused(self):
        good = {"id": 1, "call": "hello", "params": {}}
        cookies = {portal.COOKIE: S["cookie"]["admin"]}
        for name, headers, status in (
                ("no X-MCSM header", {"X-MCSM": None}, 403),
                ("another site", {"Origin": "https://evil.example"}, 403),
                ("no Origin", {"Origin": None}, 403),
                ("a form post", {"Content-Type": "application/x-www-form-urlencoded"}, 415),
                ("plain text", {"Content-Type": "text/plain"}, 415)):
            with self.subTest(name):
                self.assertEqual(req("POST", "/api/call", good, cookies=cookies, headers=headers).status, status)
        self.assertEqual(req("POST", "/api/call", good, cookies=cookies).status, 200)

    def test_body_limits(self):
        cookies = {portal.COOKIE: S["cookie"]["admin"]}
        self.assertEqual(req("POST", "/api/call", raw=b"{not json", cookies=cookies).status, 400)
        self.assertEqual(req("POST", "/api/call", raw=b"[1, 2]", cookies=cookies).status, 400)
        big = b"POST /api/login HTTP/1.1\r\nHost: portal.test\r\nOrigin: https://portal.test\r\nX-MCSM: 1\r\n" \
              b"Content-Type: application/json\r\nContent-Length: %d\r\nX-Real-IP: 10.0.4.1\r\n\r\n" % (portal.MAX_BODY + 1)
        self.assertIn(b" 413 ", raw_exchange(big))

    def test_slow_senders_cut_off(self):
        saved = portal.BODY_TIME
        portal.BODY_TIME = 1
        try:
            slow = b"POST /api/login HTTP/1.1\r\nHost: portal.test\r\nOrigin: https://portal.test\r\nX-MCSM: 1\r\n" \
                   b"Content-Type: application/json\r\nContent-Length: 50\r\nX-Real-IP: 10.0.4.2\r\n\r\n{\"na"
            self.assertIn(b" 408 ", raw_exchange(slow, wait=5))
        finally:
            portal.BODY_TIME = saved

    def test_requests_per_address_limited(self):
        saved = portal.MAX_PER_IP
        portal.MAX_PER_IP = 0
        try:
            self.assertEqual(req("GET", "/", ip="10.0.4.3").status, 429)
        finally:
            portal.MAX_PER_IP = saved
        self.assertEqual(req("GET", "/", ip="10.0.4.3").status, 200)

    def test_desktop_only_actions_refused(self):
        for name in portal.NOT_FROM_PORTAL:
            with self.subTest(name):
                st, _ = call("admin", name)
                self.assertEqual(st, 400)

    def test_errors_give_no_details(self):
        def boom(_host, _c, _p, _ctx):
            raise RuntimeError("/very/secret/path/on/this/computer")
        actions.ACTIONS["test.boom"] = actions.Action("test.boom", "view", False, False, boom)
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                st, a = call("admin", "test.boom")
        finally:
            del actions.ACTIONS["test.boom"]
        self.assertEqual((st, a), (200, {"ok": False, "error": GENERIC}))


# --------------------------------------------------------------------------
# What each user may do and see
# --------------------------------------------------------------------------

class Permissions(unittest.TestCase):
    """Permissions are checked on every action, for every server and command."""

    def assertRefused(self, who, name, params, words):
        st, a = call(who, name, params)
        self.assertEqual(st, 200)
        self.assertFalse(a["ok"], f"{who} could {name}: {a}")
        self.assertIn(words, a["error"])

    def test_viewer(self):
        self.assertRefused("viewer", "server.start", {"server": "s1"}, "permission")
        self.assertRefused("viewer", "server.send", {"server": "s1", "command": "say hi"}, "permission")
        self.assertRefused("viewer", "server.props.save", {"server": "s1", "changes": {"motd": "x"}}, "permission")
        self.assertRefused("viewer", "users.list", {}, "permission")

    def test_other_servers_hidden(self):
        self.assertRefused("viewer", "server.props.get", {"server": "s2"}, "doesn't exist")
        self.assertRefused("viewer", "server.start", {"server": "s2"}, "doesn't exist")
        _, a = call("viewer", "hello")
        self.assertEqual([s["cfg"]["id"] for s in a["value"]["servers"]], ["s1"])

    def test_command_list(self):
        c = S["host"].ctrls["s1"]
        sent = []
        c.send = lambda cmd: sent.append(cmd) or True
        try:
            for cmd in ("op Steve", "/op Steve", "OP Steve", "stop", " op Steve"):
                with self.subTest(cmd=cmd):
                    st, a = call("sayer", "server.send", {"server": "s1", "command": cmd})
                    self.assertFalse(a["ok"], cmd)
            self.assertEqual(sent, [])
            # a second command can't be slipped in on a new line: it all goes as one line
            _, a = call("sayer", "server.send", {"server": "s1", "command": "say hi\nop Steve\r\nop Alex"})
            self.assertTrue(a["ok"], a)
            self.assertEqual(sent, ["say hi op Steve op Alex"])
        finally:
            del c.send

    def test_nobody_gives_more_than_they_have(self):
        new = {"name": "newbie", "password": PW}
        self.assertRefused("manager", "users.create", dict(new, perms=["view", "settings"]), "only give")
        self.assertRefused("manager", "users.create", dict(new, perms=["view"], servers=None, commands=None)
                           | {"perms": ["view", "command"]}, "only give")
        self.assertRefused("manager", "users.update", {"name": "admin", "perms": ["view"]}, "don't have")
        self.assertRefused("manager", "users.set_password", {"name": "admin", "password": PW + "!"}, "don't have")
        self.assertRefused("manager", "users.delete", {"name": "admin"}, "don't have")
        self.assertRefused("manager", "users.update", {"name": "manager", "disabled": True}, "own account")

    def test_password_rules(self):
        for pw, words in (("short", "at least"), ("aaaaaaaaaaaaaaaa", "different"),
                          ("xx-newbie2-password", "user name")):
            with self.subTest(pw=pw):
                self.assertRefused("admin", "users.create", {"name": "newbie2", "password": pw, "perms": ["view"]}, words)

    def test_events_filtered(self):
        viewer = actions.Session("v", {"view"}, servers={"s1"})
        self.assertIsNone(actions.event_for(viewer, {"ev": "server", "id": "s2"}))
        self.assertIsNotNone(actions.event_for(viewer, {"ev": "server", "id": "s1"}))
        ev = actions.event_for(viewer, {"ev": "cfg", "id": "s1", "cfg": {"id": "s1", "dir": "/x", "java_path": "/j"}})
        self.assertNotIn("dir", ev["cfg"])
        self.assertNotIn("java_path", ev["cfg"])


class SecretsHidden(unittest.TestCase):
    """Portal users never see passwords from server.properties or folders on this computer."""

    def test_snapshot(self):
        _, a = call("admin", "hello")
        text = json.dumps(a)
        self.assertTrue(a["ok"])
        self.assertNotIn(RCON_SECRET, text)
        self.assertNotIn(S["dir"], text, "no folder paths on this computer")
        props = a["value"]["servers"][0]["props"]["values"]
        self.assertIn("motd", props)
        self.assertNotIn("rcon.password", props)

    def test_props_get(self):
        _, a = call("admin", "server.props.get", {"server": "s1"})
        self.assertNotIn(RCON_SECRET, json.dumps(a))

    def test_owner_sees_them(self):
        snap = actions.snapshot_for(actions.owner_session(), S["host"].snapshot(S["host"].ctrls["s1"]))
        self.assertEqual(snap["props"]["values"]["rcon.password"], RCON_SECRET)

    def test_other_ways_in_and_unsafe_world_names(self):
        path = os.path.join(S["dir"], "srv", "s1", "server.properties")
        before = read(path)
        for changes, words in (({"rcon.password": "x"}, "desktop app"), ({"enable-rcon": "true"}, "desktop app"),
                               ({"enable-query": "true"}, "desktop app"),
                               ({"management-server-enabled": "true"}, "desktop app"),
                               ({"level-name": "../outside"}, "plain folder name"),
                               ({"level-name": "a/b"}, "plain folder name"),
                               ({"bad key!": "x"}, "Bad setting")):
            with self.subTest(changes=changes):
                st, a = call("admin", "server.props.save", {"server": "s1", "changes": changes})
                self.assertFalse(a["ok"])
                self.assertIn(words, a["error"])
        self.assertEqual(read(path), before)

    def test_safe_level_name(self):
        for good in ("world", "My World", "world_2"):
            self.assertTrue(core.safe_level_name(good), good)
        for bad in ("", ".", "..", "a/b", "a\\b", "../x", " world", "world ", "x\x00y", "x" * 101, None):
            self.assertFalse(core.safe_level_name(bad), repr(bad))


# --------------------------------------------------------------------------
# Uploads and pack archives
# --------------------------------------------------------------------------

class Uploads(unittest.TestCase):
    """Uploads go in a private folder per session, and only those files can be added."""

    def upload(self, who, name, data=b"PK\x03\x04", server="s1"):
        return req("POST", f"/api/upload?server={server}&name={name}", raw=data,
                   cookies={portal.COOKIE: S["cookie"][who]}, headers={"Content-Type": "application/zip"})

    def test_names_and_permission(self):
        self.assertEqual(self.upload("viewer", "a.zip").status, 403)
        self.assertEqual(self.upload("admin", ".hidden.zip").status, 400)
        self.assertEqual(self.upload("admin", "run.sh").status, 400)
        self.assertEqual(self.upload("admin", "a.zip", b"").status, 413)

    def test_size_limit(self):
        saved = portal.MAX_UPLOAD
        portal.MAX_UPLOAD = 10
        try:
            self.assertEqual(self.upload("admin", "big.zip", b"x" * 20).status, 413)
        finally:
            portal.MAX_UPLOAD = saved

    def test_upload_lands_in_a_private_folder(self):
        a = self.upload("admin", "..%2F..%2Fescape.zip")
        self.assertEqual(a.status, 200)
        path = a.json["path"]
        self.assertEqual(os.path.dirname(os.path.dirname(path)), actions.SPOOL)
        self.assertEqual(os.path.basename(path), "escape.zip")
        self.assertEqual(os.stat(os.path.dirname(path)).st_mode & 0o777, 0o700)
        # a batch name that isn't this session's own is refused
        b = req("POST", "/api/upload?server=s1&name=b.zip&batch=../../x", raw=b"x",
                cookies={portal.COOKIE: S["cookie"]["admin"]}, headers={"Content-Type": "application/zip"})
        self.assertEqual(b.status, 400)

    def test_only_own_uploads_can_be_added(self):
        other = os.path.join(actions.SPOOL, "web-someoneelse-0123456789ab")
        os.makedirs(other, exist_ok=True)
        with open(os.path.join(other, "theirs.zip"), "wb") as f:
            f.write(b"x")
        for paths in (["/etc/passwd"], [os.path.join(other, "theirs.zip")], [actions.SPOOL],
                      [os.path.join(S["dir"], "srv", "s1", "server.properties")]):
            with self.subTest(paths=paths):
                st, a = call("admin", "packs.import", {"server": "s1", "paths": paths})
                self.assertFalse(a["ok"])
                self.assertIn("you uploaded", a["error"])
        self.assertTrue(os.path.exists(os.path.join(other, "theirs.zip")), "someone else's upload is untouched")


class PackArchives(unittest.TestCase):
    """Pack archives can't write outside their folder, or unpack to something huge."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="mcsm-sec-zip-")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def zip(self, name, entries):
        p = os.path.join(self.d, name)
        with zipfile.ZipFile(p, "w") as z:
            for n, data in entries.items():
                z.writestr(n, data)
        return p

    def test_no_writing_outside(self):
        p = self.zip("evil.zip", {"pack.mcmeta": json.dumps({"pack": {"pack_format": 48}}),
                                  "data/ok.txt": "fine", "../escaped.txt": "bad", "/absolute.txt": "bad",
                                  "data/../../escaped2.txt": "bad", "..\\escaped3.txt": "bad"})
        dest = os.path.join(self.d, "out", "pack")
        with ExitStack() as stack:
            errors = []
            found = packs._collect([p], "pack.mcmeta", stack, errors)
            self.assertEqual(len(found), 1, errors)
            found[0].copy_dir(dest)
        written = sorted(os.path.relpath(os.path.join(b, f), self.d) for b, _, fs in os.walk(self.d) for f in fs)
        self.assertEqual(written, ["evil.zip", "out/pack/data/ok.txt", "out/pack/pack.mcmeta"])

    def test_too_big_or_too_many(self):
        p = self.zip("many.zip", {"pack.mcmeta": "{}", **{f"data/{i}.txt": "x" for i in range(5)}})
        saved = packs.FILES_MAX, packs.UNPACKED_MAX
        try:
            packs.FILES_MAX = 3
            with ExitStack() as stack:
                errors = []
                self.assertEqual(packs._collect([p], "pack.mcmeta", stack, errors), [])
                self.assertIn("wasn't added", errors[0])
            packs.FILES_MAX, packs.UNPACKED_MAX = 100, 4
            with ExitStack() as stack:
                errors = []
                self.assertEqual(packs._collect([p], "pack.mcmeta", stack, errors), [])
                self.assertIn("wasn't added", errors[0])
        finally:
            packs.FILES_MAX, packs.UNPACKED_MAX = saved


# --------------------------------------------------------------------------
# Building blocks
# --------------------------------------------------------------------------

PEM = "-----BEGIN CERTIFICATE-----\nMIIBszCCAVmgAwIBAgIQ\nAbCd+/==\n-----END CERTIFICATE-----\n"


class Certificate(unittest.TestCase):
    """Root only copies a small, plain file of PEM certificates, never through a link."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="mcsm-sec-cert-")
        self.dest = os.path.join(self.d, "copy.crt")

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def write(self, name, text):
        p = os.path.join(self.d, name)
        with open(p, "w") as f:
            f.write(text)
        return p

    def test_good_certificate(self):
        system.copy_certificate(self.write("good.crt", PEM), self.dest)
        self.assertEqual(read(self.dest), PEM)
        self.assertEqual(os.stat(self.dest).st_mode & 0o777, 0o644)

    def test_refused(self):
        secret = self.write("secret.txt", "a private key\n")
        link = os.path.join(self.d, "link.crt")
        os.symlink(self.write("linked.crt", PEM), link)
        folder = os.path.join(self.d, "folder.crt")
        os.mkdir(folder)
        cases = {"a link": link, "a folder": folder, "not a certificate": secret,
                 "a certificate plus more": self.write("more.crt", PEM + "PRIVATE KEY\n"),
                 "too big": self.write("big.crt", PEM * 2000), "missing": os.path.join(self.d, "none.crt")}
        for what, src in cases.items():
            with self.subTest(what):
                with self.assertRaises(system.Fail):
                    system.copy_certificate(src, self.dest)
                self.assertFalse(os.path.exists(self.dest))

    def test_never_writes_through_a_link(self):
        target = self.write("target.txt", "untouched")
        os.symlink(target, self.dest + ".new")
        with self.assertRaises(OSError):
            system.copy_certificate(self.write("good.crt", PEM), self.dest)
        self.assertEqual(read(target), "untouched")


class Passwords(unittest.TestCase):
    """Passwords are kept only as slow, salted hashes."""

    def test_hash(self):
        h1, h2 = U.hash_password(PW), U.hash_password(PW)
        self.assertTrue(h1.startswith("scrypt$"))
        self.assertNotIn(PW, h1)
        self.assertNotEqual(h1, h2, "each hash has its own salt")
        self.assertTrue(U.check_password(PW, h1))
        self.assertFalse(U.check_password(PW + "x", h1))
        self.assertFalse(U.check_password(PW, "not a hash"))

    def test_user_file(self):
        path = S["host"].users.path
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(os.path.dirname(path)).st_mode & 0o777, 0o700)
        self.assertNotIn(PW, read(path))

    def test_public_view_has_no_secrets(self):
        text = json.dumps(S["host"].users.list())
        self.assertNotIn("scrypt", text)
        for secret in S["secret"].values():
            if secret:
                self.assertNotIn(secret, text)


class AuthenticatorCodes(unittest.TestCase):
    """TOTP codes match RFC 6238's own test values, and each can be used once."""

    SECRET = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"   # "12345678901234567890"

    def test_rfc6238(self):
        for t, code in ((59, "94287082"), (1111111109, "07081804"), (1111111111, "14050471"),
                        (1234567890, "89005924"), (2000000000, "69279037"), (20000000000, "65353130")):
            self.assertEqual(totp.code_at(self.SECRET, t // 30, digits=8), code, t)

    def test_window_and_reuse(self):
        t = 1_700_000_000
        now = totp.now_step(t)
        self.assertEqual(totp.verify(self.SECRET, totp.code_at(self.SECRET, now), t=t), now)
        self.assertEqual(totp.verify(self.SECRET, totp.code_at(self.SECRET, now - 1), t=t), now - 1)
        self.assertIsNone(totp.verify(self.SECRET, totp.code_at(self.SECRET, now - 3), t=t), "too old")
        self.assertIsNone(totp.verify(self.SECRET, totp.code_at(self.SECRET, now), last_step=now, t=t), "used")
        self.assertIsNone(totp.verify(self.SECRET, "12345", t=t))
        self.assertIsNone(totp.verify(self.SECRET, "", t=t))


class ActivityLog(unittest.TestCase):
    """The activity log records sign-ins and changes, never passwords, codes or secrets."""

    def test_sanitise(self):
        out = U.sanitise({"name": "bob", "password": PW, "current_password": PW, "totp_secret": "ABC",
                          "code": "123456", "nested": {"token": "t", "ok": 1}, "long": "x" * 1000})
        self.assertEqual(out["name"], "bob")
        for k in ("password", "current_password", "totp_secret", "code"):
            self.assertEqual(out[k], "•••")
        self.assertEqual(out["nested"], {"token": "•••", "ok": 1})
        self.assertLess(len(out["long"]), 310)

    def test_log_file(self):
        call("admin", "users.create", {"name": "logged", "password": "Another-good-pass-42", "perms": ["view"]})
        path = S["host"].audit.path
        text = read(path)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertIn('"login"', text)
        self.assertIn("users.create", text)
        for secret in [PW, "Another-good-pass-42"] + [s for s in S["secret"].values() if s]:
            self.assertNotIn(secret, text)


if __name__ == "__main__":
    unittest.main()
