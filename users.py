# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Web portal users: who may sign in, with what password and authenticator app, and what they
may do; plus the activity log.

Kept in the service's own settings folder (portal/users.json, readable only by the service). A
password is never stored, only an scrypt hash of it (slow on purpose, so a stolen file can't be
used to guess passwords quickly). Signing in takes the password and a code from the user's
authenticator app; five wrong tries lock the user out for 15 minutes.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time

import totp

NAME_RE = re.compile(r"[A-Za-z0-9_.-]{1,32}")
MIN_PASSWORD = 12
MAX_PASSWORD = 256
MAX_USERS = 100
MAX_LIST = 500           # servers or commands in one user's list

LOCK_AFTER = 5           # wrong tries in a row
LOCK_FOR = 15 * 60       # seconds

# scrypt: 128 MiB of memory and about a quarter of a second per try
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 17, 8, 1
SCRYPT_MAXMEM = 256 * 1024 * 1024
# At most two passwords are hashed at once (each takes 128 MiB): sign-ins, new passwords…
HASHING = threading.BoundedSemaphore(2)

COMMAND_RE = re.compile(r"[a-z0-9_:.-]{1,64}")


class UserError(Exception):
    """A problem to show as is (bad input, not allowed…)."""


# --------------------------------------------------------------------------
# Passwords
# --------------------------------------------------------------------------

def hash_password(password, salt=None, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P):
    """The stored form of a password: "scrypt$n$r$p$salt$hash" (salt and hash in base64)."""
    salt = salt or secrets.token_bytes(16)
    with HASHING:
        h = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, maxmem=SCRYPT_MAXMEM, dklen=32)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731 - short helper
    return f"scrypt${n}${r}${p}${b64(salt)}${b64(h)}"


def check_password(password, stored):
    """True if password matches the stored hash (compared in constant time)."""
    try:
        kind, n, r, p, salt, h = stored.split("$")
        if kind != "scrypt":
            return False
        want = base64.b64decode(h)
        with HASHING:
            got = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt), n=int(n), r=int(r),
                                 p=int(p), maxmem=SCRYPT_MAXMEM, dklen=len(want))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)


# Checked against when the user doesn't exist, so that takes as long as a wrong password
_DUMMY = None


def _dummy_hash():
    """A hash of a random password, made once."""
    global _DUMMY
    if _DUMMY is None:
        _DUMMY = hash_password(secrets.token_urlsafe(16))
    return _DUMMY


def password_problem(name, password):
    """Why a new password isn't good enough (text), or None if it's fine."""
    if not isinstance(password, str):
        return "Enter a password."
    if len(password) < MIN_PASSWORD:
        return f"The password must be at least {MIN_PASSWORD} characters long."
    if len(password) > MAX_PASSWORD:
        return f"The password can't be longer than {MAX_PASSWORD} characters."
    if password.strip().lower() == (name or "").lower() or (name and name.lower() in password.lower()):
        return "The password can't contain the user name."
    if len(set(password)) < 5:
        return "The password needs more different characters."
    return None


# --------------------------------------------------------------------------
# What a user may do
# --------------------------------------------------------------------------

def clean_grants(params, all_perms):
    """The perms, servers and commands in params, checked (UserError if wrong).

    perms: a list of permission names. servers: None (all servers) or a list of server ids.
    commands: None (any command) or a list of console command names.
    """
    perms = params.get("perms", [])
    if not isinstance(perms, list) or not all(isinstance(p, str) and p in all_perms for p in perms):
        raise UserError("Unknown permission.")
    servers = params.get("servers")
    if servers is not None:
        if (not isinstance(servers, list) or len(servers) > MAX_LIST
                or not all(isinstance(s, str) and 0 < len(s) <= 64 for s in servers)):
            raise UserError("Bad server list.")
        servers = sorted(set(servers))
    commands = params.get("commands")
    if commands is not None:
        if not isinstance(commands, list) or len(commands) > MAX_LIST:
            raise UserError("Bad command list.")
        commands = sorted({c.strip().lstrip("/").lower() for c in commands if isinstance(c, str) and c.strip()})
        if not all(COMMAND_RE.fullmatch(c) for c in commands):
            raise UserError("A command name can only have letters, digits and _ : . -")
    perms = sorted(set(perms))
    if "view" not in perms and perms:
        perms = sorted(set(perms) | {"view"})          # everything else needs seeing the server
    return perms, servers, commands


def within(granter, perms, servers, commands):
    """True if a set of grants is no more than the granter (a Session) has: nobody can give
    away more than they have themselves."""
    if not set(perms) <= granter.perms:
        return False
    if granter.servers is not None and (servers is None or not set(servers) <= granter.servers):
        return False
    if "command" in perms and granter.commands is not None:
        if commands is None or not set(commands) <= granter.commands:
            return False
    return True


# --------------------------------------------------------------------------
# The store
# --------------------------------------------------------------------------

class UserStore:
    """The portal's users, in a JSON file only the service can read.

    Each user: {"pw": hash, "totp": secret or None (not set up yet), "totp_last": last code's
    time step, "perms": [...], "servers": [...] or None, "commands": [...] or None,
    "disabled": bool, "created": time, "created_by": name, "last_login": time or None,
    "failed": wrong tries in a row, "locked_until": time, "epoch": bumped when the password or
    authenticator changes (signs the user out everywhere), "rev": bumped on any change}.
    """

    def __init__(self, folder):
        """folder: where users.json is kept (made, private, if missing)."""
        self.folder = folder
        self.path = os.path.join(folder, "users.json")
        self.lock = threading.RLock()
        self.users = {}
        self._load()

    # ---- the file --------------------------------------------------------------
    def _load(self):
        """Read the file (an empty store if there isn't one)."""
        try:
            with open(self.path) as f:
                data = json.load(f)
            users = data.get("users", {})
            self.users = {k: v for k, v in users.items() if NAME_RE.fullmatch(k) and isinstance(v, dict)}
        except FileNotFoundError:
            self.users = {}

    def _save(self):
        """Write the file safely (a new file put in place), readable only by the service."""
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        os.chmod(self.folder, 0o700)
        tmp = self.path + ".new"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"version": 1, "users": self.users}, f, indent=1, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    # ---- looking -----------------------------------------------------------------
    def get(self, name):
        """A user's record (do not change it), or None."""
        return self.users.get(name) if isinstance(name, str) else None

    def public(self, name):
        """What can be shown about a user (no password hash or secret)."""
        u = self.users[name]
        now = time.time()
        return {"name": name, "perms": u["perms"], "servers": u["servers"], "commands": u["commands"],
                "disabled": u.get("disabled", False), "totp_set": bool(u.get("totp")),
                "created": u.get("created"), "created_by": u.get("created_by"),
                "last_login": u.get("last_login"),
                "locked": u.get("locked_until", 0) > now}

    def list(self):
        """Every user, as public() gives them, by name."""
        with self.lock:
            return [self.public(n) for n in sorted(self.users, key=str.lower)]

    # ---- changing ---------------------------------------------------------------
    def _check_new(self, name, password):
        """Refuse a new user's name or password (UserError)."""
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            raise UserError("A user name is 1 to 32 letters, digits, dots, dashes or underscores.")
        if any(n.lower() == name.lower() for n in self.users):
            raise UserError("There's already a user with that name.")
        if len(self.users) >= MAX_USERS:
            raise UserError(f"There can be at most {MAX_USERS} users.")
        problem = password_problem(name, password)
        if problem:
            raise UserError(problem)

    def create(self, name, password, perms, servers, commands, by, totp_secret=None):
        """Add a user. totp_secret: an authenticator already set up (checked by whoever made
        it); without one the user sets it up when they first sign in. The password is hashed
        outside the lock (it takes a moment), so call this from a worker thread."""
        with self.lock:
            self._check_new(name, password)
            secret = self._check_secret(totp_secret)
        pw = hash_password(password)
        with self.lock:
            self._check_new(name, password)     # again: someone may have taken the name meanwhile
            self.users[name] = {
                "pw": pw, "totp": secret, "totp_last": None,
                "perms": perms, "servers": servers, "commands": commands, "disabled": False,
                "created": int(time.time()), "created_by": by, "last_login": None,
                "failed": 0, "locked_until": 0, "epoch": 1, "rev": 1}
            self._save()

    def update(self, name, perms=None, servers=..., commands=..., disabled=None):
        """Change what a user may do (arguments left out stay as they are)."""
        with self.lock:
            u = self._need(name)
            if perms is not None:
                u["perms"] = perms
            if servers is not ...:
                u["servers"] = servers
            if commands is not ...:
                u["commands"] = commands
            if disabled is not None:
                u["disabled"] = bool(disabled)
                if disabled:
                    u["epoch"] += 1
            u["rev"] += 1
            self._save()

    def set_password(self, name, password):
        """Give a user a new password (signs them out everywhere and unlocks them). Hashed
        outside the lock: call this from a worker thread."""
        with self.lock:
            self._need(name)
        problem = password_problem(name, password)
        if problem:
            raise UserError(problem)
        pw = hash_password(password)
        with self.lock:
            u = self._need(name)
            u["pw"] = pw
            u.update(failed=0, locked_until=0)
            u["epoch"] += 1
            u["rev"] += 1
            self._save()

    def set_totp(self, name, secret):
        """Set (or, with None, clear so it's set up at next sign-in) a user's authenticator.
        Signs them out everywhere."""
        with self.lock:
            u = self._need(name)
            u["totp"] = self._check_secret(secret)
            u["totp_last"] = None
            u["epoch"] += 1
            u["rev"] += 1
            self._save()

    def unlock(self, name):
        """Let a locked-out user try again now."""
        with self.lock:
            u = self._need(name)
            u.update(failed=0, locked_until=0)
            u["rev"] += 1
            self._save()

    def delete(self, name):
        """Remove a user (signs them out everywhere)."""
        with self.lock:
            self._need(name)
            del self.users[name]
            self._save()

    def add_server(self, name, sid):
        """Let a user with a server list see a server they just set up."""
        with self.lock:
            u = self.users.get(name)
            if u is not None and u["servers"] is not None and sid not in u["servers"]:
                u["servers"] = sorted(set(u["servers"]) | {sid})
                u["rev"] += 1
                self._save()

    def _need(self, name):
        """The user's record (UserError if there's no such user)."""
        u = self.get(name)
        if u is None:
            raise UserError("There's no such user.")
        return u

    @staticmethod
    def _check_secret(secret):
        """A checked authenticator secret, or None."""
        if secret is None:
            return None
        if not isinstance(secret, str) or not re.fullmatch(r"[A-Z2-7]{26,64}", secret):
            raise UserError("Bad authenticator secret.")
        return secret

    # ---- signing in ---------------------------------------------------------------
    def check_password(self, name, password):
        """Step one of signing in. Returns the user's record if the password is right and the
        user may sign in, else None. Every failure looks the same and takes about as long (so
        nobody can find out which user names exist); wrong tries count towards a lockout."""
        with self.lock:
            u = self.get(name)
            locked = u is not None and (u.get("locked_until", 0) > time.time() or u.get("disabled"))
        ok = check_password(password if isinstance(password, str) else "",
                            u["pw"] if u is not None else _dummy_hash())
        if u is None or locked:
            return None
        if not ok:
            self._failed(name)
            return None
        return u

    def check_code(self, name, code):
        """Step two: the authenticator code. True if right (it can't be used again); a wrong
        code counts towards the lockout."""
        with self.lock:
            u = self.get(name)
            if u is None or not u.get("totp") or u.get("disabled") or u.get("locked_until", 0) > time.time():
                return False
            step = totp.verify(u["totp"], code, u.get("totp_last"))
            if step is None:
                self._failed(name)
                return False
            u.update(totp_last=step, failed=0, last_login=int(time.time()))
            self._save()
            return True

    def enroll(self, name, secret, code):
        """First sign-in without an authenticator: set it up, if the code from the app is
        right. True if it worked."""
        with self.lock:
            u = self.get(name)
            if u is None or u.get("totp") or u.get("disabled"):
                return False
            self._check_secret(secret)
            step = totp.verify(secret, code)
            if step is None:
                self._failed(name)
                return False
            u.update(totp=secret, totp_last=step, failed=0, last_login=int(time.time()))
            u["rev"] += 1
            self._save()
            return True

    def _failed(self, name):
        """Count a wrong try, locking the user out after too many."""
        with self.lock:
            u = self.get(name)
            if u is None:
                return
            u["failed"] = u.get("failed", 0) + 1
            if u["failed"] >= LOCK_AFTER:
                u["locked_until"] = int(time.time()) + LOCK_FOR
                u["failed"] = 0
            self._save()


class RateLimit:
    """At most `count` tries per `per` seconds from one place (an IP address)."""

    def __init__(self, count=10, per=60):
        """See the class docstring."""
        self.count, self.per = count, per
        self.tries = {}
        self.lock = threading.Lock()

    def allow(self, key):
        """True if another try from key is allowed now (and counts it)."""
        now = time.time()
        with self.lock:
            if len(self.tries) > 10000:
                self.tries = {k: v for k, v in self.tries.items() if v and v[-1] > now - self.per}
            recent = [t for t in self.tries.get(key, []) if t > now - self.per]
            if len(recent) >= self.count:
                self.tries[key] = recent
                return False
            recent.append(now)
            self.tries[key] = recent
            return True


# --------------------------------------------------------------------------
# The activity log
# --------------------------------------------------------------------------

SECRET_KEYS = re.compile(r"pass|secret|totp|code|token", re.I)


def sanitise(params, depth=0):
    """params with anything secret taken out and long values cut short, for the log."""
    if depth > 3:
        return "…"
    if isinstance(params, dict):
        return {str(k)[:64]: ("•••" if SECRET_KEYS.search(str(k)) else sanitise(v, depth + 1))
                for k, v in list(params.items())[:40]}
    if isinstance(params, list):
        out = [sanitise(v, depth + 1) for v in params[:40]]
        return out + ["…"] if len(params) > 40 else out
    if isinstance(params, str):
        return params[:300] + ("…" if len(params) > 300 else "")
    if isinstance(params, (int, float, bool)) or params is None:
        return params
    return str(params)[:100]


class AuditLog:
    """Who did what, when: one JSON line per entry in audit.log (and older ones in audit.log.1
    to .3, each up to about 2 MB)."""

    MAX_BYTES = 2 * 1024 * 1024
    KEEP = 3

    def __init__(self, folder):
        """folder: where the log files go."""
        self.folder = folder
        self.path = os.path.join(folder, "audit.log")
        self.lock = threading.Lock()

    def add(self, who, what, server=None, params=None, ok=True, error=None, ip=None):
        """Add an entry."""
        e = {"t": round(time.time(), 3), "who": who, "what": what}
        if server:
            e["server"] = server
        if params:
            e["params"] = sanitise(params)
        if ip:
            e["ip"] = ip
        e["ok"] = bool(ok)
        if error:
            e["error"] = str(error)[:300]
        line = json.dumps(e, ensure_ascii=False) + "\n"
        with self.lock:
            try:
                os.makedirs(self.folder, mode=0o700, exist_ok=True)
                if os.path.exists(self.path) and os.path.getsize(self.path) > self.MAX_BYTES:
                    for i in range(self.KEEP - 1, 0, -1):
                        if os.path.exists(f"{self.path}.{i}"):
                            os.replace(f"{self.path}.{i}", f"{self.path}.{i + 1}")
                    os.replace(self.path, self.path + ".1")
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                with os.fdopen(fd, "a") as f:
                    f.write(line)
            except OSError as ex:
                print(f"Couldn't write to the activity log: {ex}", flush=True)

    def recent(self, limit=200, before=None):
        """The newest entries first, at most limit, older than time `before` if given."""
        out = []
        with self.lock:
            for i in range(0, self.KEEP + 1):
                p = self.path if i == 0 else f"{self.path}.{i}"
                try:
                    with open(p, encoding="utf-8", errors="replace") as f:
                        lines = f.readlines()
                except FileNotFoundError:
                    continue
                for line in reversed(lines):
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    if before is not None and e.get("t", 0) >= before:
                        continue
                    out.append(e)
                    if len(out) >= limit:
                        return out
        return out
