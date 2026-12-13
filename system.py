#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Sets up (and removes) the system-wide background service needed for remote access.

Run as root through pkexec, so the system password is asked for every change. The desktop app
starts it; it only uses Python's standard library, so it runs with the system's python3.

    install --kind appimage|source --source PATH    set everything up (see install())
    update  --kind appimage|source --source PATH    put in a new version of the app's code
    uninstall                                        take it all away; servers go back home
    check   (no root needed)                         say what install would do, as JSON

What install does, in order (each step is printed as "STEP n/N: …" for the app to show):
  1. checks: root, systemd, no servers running in the user's own background service, disk space
  2. creates the system user "mcserver" (no login, no password), home /var/lib/mc-server-manager
  3. installs the app's code in /opt/mc-server-manager/releases/<code id> (owned by root, not
     writable by anyone else), with /opt/mc-server-manager/current pointing at it
  4. writes /etc/mc-server-manager/install.json (who the owner is), the polkit rule that makes
     the app ask for the password, and the systemd service
  5. copies the servers to /var/lib/mc-server-manager/servers, checks every file of every copy
     (size and SHA-256), and hands them to mcserver; the owner keeps full access (ACLs)
  6. installs Caddy from Caddy's official repository (key fingerprint checked), switched off
     until the web portal is turned on
  7. starts the service and checks it has every server
  8. only then deletes the original server folders

The owner is the user who ran pkexec (PKEXEC_UID), never a value passed on the command line.
"""

import argparse
import glob
import hashlib
import json
import os
import pwd
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request

SYSTEM_USER = "mcserver"
OPT = "/opt/mc-server-manager"
DATA = "/var/lib/mc-server-manager"
SERVERS = DATA + "/servers"
SPOOL = DATA + "/incoming"
ETC = "/etc/mc-server-manager"
INSTALL_FILE = ETC + "/install.json"
RUN_DIR = "/run/mc-server-manager"
SOCKET = RUN_DIR + "/service.sock"
UNIT = "mc-server-manager.service"
UNIT_FILE = "/etc/systemd/system/" + UNIT
POLICY_ID = "io.github.McServerManager.admin"
POLICY_FILE = f"/usr/share/polkit-1/actions/{POLICY_ID}.policy"
HELPER = OPT + "/mcsm-admin"
KEEP_RELEASES = 2

CADDY_KEY_URL = "https://dl.cloudsmith.io/public/caddy/stable/gpg.key"
CADDY_FPR = "65760C51EDEA2017CEA2CA15155B6D79CA56EA34"
CADDY_KEYRING = "/usr/share/keyrings/caddy-stable-archive-keyring.gpg"
CADDY_LIST = "/etc/apt/sources.list.d/caddy-stable.list"
# Caddy's repository must win over other copies of Caddy (Ubuntu Pro ranks its own older one higher)
CADDY_PIN = "/etc/apt/preferences.d/caddy-stable"
CADDY_ORIGIN = "dl.cloudsmith.io"
CADDY_REPO = "https://dl.cloudsmith.io/public/caddy/stable/deb/debian any-version main"
CADDY_SITE_DIR = "/etc/caddy/mc-server-manager"
CADDYFILE = "/etc/caddy/Caddyfile"
# The mark uses the app's ID, not its name, so it never has to change. Marks written by older
# versions (under the app's earlier names) are still recognised, so their set-ups can be updated
# and removed.
CADDY_MARK = "# Written by io.github.McServerManager."
OLD_CADDY_MARKS = ("# Written by Worldkeeper.", "# Written by Minecraft Server Manager.")
CADDY_CA = "/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt"
PORTAL_GROUP = "mcsm-portal"            # Caddy and the service: who may use the portal's socket
PORTAL_FILE = ETC + "/portal.json"
PORTAL_CA = ETC + "/portal-ca.crt"      # Caddy's root certificate, for the owner to put on devices
PORTAL_SOCKET = RUN_DIR + "/portal/portal.sock"
DEFAULT_PORT = 8443
PRIVATE_NETS = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")


class Fail(Exception):
    """A step failed: the message says why, in words for the user."""


def say(text):
    """Print a line for the app (which shows it as it comes)."""
    print(text, flush=True)


def run(cmd, check=True, **kw):
    """Run a command, its output going to ours. Raises Fail if it fails (check=True)."""
    say("  $ " + " ".join(cmd))
    p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       text=True, **kw)
    for line in p.stdout.splitlines()[-30:]:
        say("    " + line)
    if check and p.returncode != 0:
        raise Fail(f"{cmd[0]} failed (exit code {p.returncode}).")
    return p


# --------------------------------------------------------------------------
# Who and what
# --------------------------------------------------------------------------

def owner():
    """The user who asked for this (through pkexec or sudo), as a pwd entry. Never root."""
    uid = os.environ.get("PKEXEC_UID") or os.environ.get("SUDO_UID")
    if uid is None and os.geteuid() != 0:
        uid = str(os.getuid())
    if not uid or not uid.isdigit() or int(uid) == 0:
        raise Fail("Run this from the app (it needs to know which user is setting it up).")
    return pwd.getpwuid(int(uid))


def user_config(pw):
    """The owner's own app settings file."""
    return os.path.join(pw.pw_dir, ".config", "mc-server-manager", "servers.json")


def load_json(path, default=None):
    """Read a JSON file (default if missing or broken)."""
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, data, mode=0o644, uid=0, gid=0):
    """Write a JSON file safely (temporary file, then renamed into place)."""
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.chmod(tmp, mode)
    os.chown(tmp, uid, gid)
    os.replace(tmp, path)


def code_id(app_dir):
    """The fingerprint of the app's code and portal pages (the same as service.code_id)."""
    h = hashlib.sha256()
    base = app_dir
    files = glob.glob(os.path.join(base, "*.py")) + glob.glob(os.path.join(base, "portal", "*"))
    for f in sorted(files, key=lambda x: os.path.relpath(x, base)):
        with open(f, "rb") as fh:
            h.update(os.path.relpath(f, base).encode() + b"\0" + fh.read())
    return h.hexdigest()[:16]


def folder_bytes(path):
    """Total size of the files under path."""
    total = 0
    for root, _dirs, files in os.walk(path):
        for n in files:
            try:
                total += os.lstat(os.path.join(root, n)).st_size
            except OSError:
                pass
    return total


def user_service_running(pw):
    """True if the owner's own (per-user) background service is answering."""
    path = os.path.join("/run/user", str(pw.pw_uid), "mc-server-manager", "service.sock")
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(2)
    try:
        s.connect(path)
        return True
    except OSError:
        return False
    finally:
        s.close()


def plan(pw):
    """What install would do with the owner's servers: [{name, from, to, bytes}], free space."""
    cfg = load_json(user_config(pw), {}) or {}
    servers = cfg.get("servers") or []
    used = set()
    out = []
    for s in servers:
        base = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in s.get("name") or "server").strip("-")
        base = base or "server"
        name, i = base, 2
        while name in used or os.path.exists(os.path.join(SERVERS, name)):
            name, i = f"{base}-{i}", i + 1
        used.add(name)
        src = s.get("dir") or ""
        out.append({"id": s.get("id"), "name": s.get("name"), "from": src, "to": os.path.join(SERVERS, name),
                    "bytes": folder_bytes(src) if os.path.isdir(src) else 0, "exists": os.path.isdir(src),
                    "backup_dir": s.get("backup_dir") or ""})
    target = DATA if os.path.isdir(DATA) else "/var/lib"
    return {"servers": out, "free": shutil.disk_usage(target).free, "installed": os.path.exists(INSTALL_FILE),
            "apt": shutil.which("apt-get") is not None, "caddy": shutil.which("caddy") is not None}


# --------------------------------------------------------------------------
# Steps
# --------------------------------------------------------------------------

def make_user():
    """Create the system user mcserver (no login shell, no password) and its folders."""
    try:
        pwd.getpwnam(SYSTEM_USER)
        say(f"  The system user {SYSTEM_USER} already exists.")
    except KeyError:
        nologin = shutil.which("nologin") or "/usr/sbin/nologin"
        run(["useradd", "--system", "--user-group", "--home-dir", DATA, "--no-create-home",
             "--shell", nologin, "--comment", "Overworldly", SYSTEM_USER])
    pw = pwd.getpwnam(SYSTEM_USER)
    for d, mode in ((DATA, 0o750), (SERVERS, 0o770), (SPOOL, 0o770), (DATA + "/.config", 0o700),
                    (DATA + "/.config/mc-server-manager", 0o700), (DATA + "/.cache", 0o700)):
        os.makedirs(d, exist_ok=True)
        st = os.lstat(d)
        if stat.S_ISLNK(st.st_mode):
            raise Fail(f"{d} is a link; refusing to use it.")
        os.chown(d, pw.pw_uid, pw.pw_gid)
        os.chmod(d, mode)
    return pw


def grant_owner(owner_pw, sys_pw):
    """Give the owner access to the servers and the incoming folder (and mcserver to whatever
    the owner puts there), with ACLs: no group membership, so no logging out and in again."""
    if not shutil.which("setfacl"):
        raise Fail("setfacl is missing (install the 'acl' package).")
    o, m = owner_pw.pw_name, sys_pw.pw_name
    run(["setfacl", "-m", f"u:{o}:x", DATA])
    for d in (SERVERS, SPOOL):
        run(["setfacl", "-R", "-m", f"u:{o}:rwX,u:{m}:rwX", d])
        run(["setfacl", "-R", "-d", "-m", f"u:{o}:rwX,u:{m}:rwX", d])


def install_release(kind, source):
    """Copy the app's code into /opt/mc-server-manager/releases/<code id>. Returns the id.

    The source is first copied into a folder only root can write to, so nothing can change it
    while it's being installed. An AppImage is unpacked there (root can't read inside the
    user's mounted AppImage)."""
    os.makedirs(OPT + "/releases", exist_ok=True)
    os.chmod(OPT, 0o755)
    stage = tempfile.mkdtemp(prefix=".stage-", dir=OPT)
    os.chmod(stage, 0o700)
    try:
        if kind == "appimage":
            if not os.path.isfile(source):
                raise Fail(f"{source} is not a file.")
            img = os.path.join(stage, "app.AppImage")
            shutil.copyfile(source, img)
            os.chmod(img, 0o700)
            run([img, "--appimage-extract"], cwd=stage)
            os.remove(img)
            root = os.path.join(stage, "squashfs-root")
            app = os.path.join(root, "usr", "share", "mc-server-manager")
            run_cmd = f'exec "{OPT}/current/AppRun" --service --system'
        else:
            root = os.path.join(stage, "release")
            app = os.path.join(root, "app")
            os.makedirs(app)
            # links are skipped: root must never copy a file it was pointed at somewhere else
            for f in glob.glob(os.path.join(source, "*.py")) + [os.path.join(source, n) for n in ("VERSION", "CHANGELOG.md", "LICENSE")]:
                if not os.path.islink(f) and os.path.isfile(f):
                    shutil.copy2(f, app, follow_symlinks=False)
            docs = os.path.join(source, "docs")
            if os.path.isdir(docs) and not os.path.islink(docs):
                shutil.copytree(docs, os.path.join(app, "docs"), symlinks=True,
                                ignore=lambda d, names: [n for n in names if os.path.islink(os.path.join(d, n))])
            page = os.path.join(source, "portal")
            if os.path.isdir(page) and not os.path.islink(page):
                shutil.copytree(page, os.path.join(app, "portal"), symlinks=True,
                                ignore=lambda d, names: [n for n in names if os.path.islink(os.path.join(d, n))])
            py = shutil.which("python3") or "/usr/bin/python3"
            p = subprocess.run([py, "-c", "import gi; gi.require_version('GLib', '2.0')"], capture_output=True)
            if p.returncode != 0:
                raise Fail("The system's python3 can't use GLib (install python3-gi).")
            run([py, "-m", "compileall", "-q", app], check=False)
            run_cmd = f'exec "{py}" -E -s "{OPT}/current/app/service.py" --system'
        if not os.path.isfile(os.path.join(app, "service.py")):
            raise Fail("The app's files weren't found in the source.")
        if kind == "appimage":
            os.symlink("usr/share/mc-server-manager", os.path.join(root, "app"))
        rid = code_id(app)
        with open(os.path.join(root, "run-service"), "w") as f:
            f.write("#!/bin/sh\n# Started by systemd as the mcserver user.\n" + run_cmd + ' "$@"\n')
        os.chmod(os.path.join(root, "run-service"), 0o755)
        # root owns everything and nobody else may change it, but everyone may read it (an
        # AppImage unpacks with folders only their owner can open); programs stay programs
        for dirpath, dirs, files in os.walk(root):
            for n in dirs + files:
                p = os.path.join(dirpath, n)
                os.lchown(p, 0, 0)
                st = os.lstat(p)
                if stat.S_ISDIR(st.st_mode):
                    os.chmod(p, 0o755)
                elif stat.S_ISREG(st.st_mode):
                    os.chmod(p, 0o755 if st.st_mode & 0o100 else 0o644)
        os.chown(root, 0, 0)
        os.chmod(root, 0o755)
        dest = os.path.join(OPT, "releases", rid)
        if os.path.exists(dest):
            shutil.rmtree(dest)
        os.rename(root, dest)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
    tmp = os.path.join(OPT, ".current-new")
    if os.path.lexists(tmp):
        os.remove(tmp)
    os.symlink(f"releases/{rid}", tmp)
    os.replace(tmp, os.path.join(OPT, "current"))
    # the helper the polkit rule points at (stdlib only: runs with the system's python3)
    with open(HELPER + ".new", "w") as f:
        f.write(f'#!/bin/sh\n# Remote access set-up for Overworldly (run through pkexec).\n'
                f'exec /usr/bin/python3 -I "{OPT}/current/app/system.py" "$@"\n')
    os.chmod(HELPER + ".new", 0o755)
    os.replace(HELPER + ".new", HELPER)
    # keep this release and the one before
    rel = sorted(glob.glob(OPT + "/releases/*"), key=os.path.getmtime, reverse=True)
    for old in rel[KEEP_RELEASES:]:
        if os.path.basename(old) != rid:
            shutil.rmtree(old, ignore_errors=True)
    say(f"  Installed version {rid}.")
    return rid


POLICY = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE policyconfig PUBLIC "-//freedesktop//DTD PolicyKit Policy Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/PolicyKit/1/policyconfig.dtd">
<policyconfig>
  <vendor>Overworldly</vendor>
  <action id="{POLICY_ID}">
    <description>Change remote access to your Minecraft servers</description>
    <message>Changing remote access to your Minecraft servers needs your password.</message>
    <defaults>
      <allow_any>auth_admin</allow_any>
      <allow_inactive>auth_admin</allow_inactive>
      <allow_active>auth_admin</allow_active>
    </defaults>
    <annotate key="org.freedesktop.policykit.exec.path">{HELPER}</annotate>
  </action>
</policyconfig>
"""

UNIT_TEXT = f"""[Unit]
Description=Overworldly background service
Documentation=file://{OPT}/current/app/docs/index.html
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={SYSTEM_USER}
Group={SYSTEM_USER}
# lets the service hand the web portal's socket to Caddy (and nobody else)
SupplementaryGroups={PORTAL_GROUP}
ExecStart={OPT}/current/run-service
Environment=HOME={DATA} XDG_CONFIG_HOME={DATA}/.config XDG_CACHE_HOME={DATA}/.cache
Environment=XDG_DATA_HOME={DATA}/.local/share MCSM_SYSTEM=1 MCSM_SERVERS_DIR={SERVERS} MCSM_SPOOL={SPOOL}
WorkingDirectory={DATA}
RuntimeDirectory=mc-server-manager
RuntimeDirectoryMode=0755
UMask=0007
# On stop, only the service gets SIGTERM: it stops each server safely (saving the world), then exits.
KillMode=mixed
TimeoutStopSec=200
Restart=on-failure
RestartSec=5

# Sandboxing: the service can only write to its own folder, can't see /home, and has no privileges.
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths={DATA}
ProtectHome=yes
PrivateTmp=yes
PrivateDevices=yes
ProtectKernelTunables=yes
ProtectKernelModules=yes
ProtectKernelLogs=yes
ProtectControlGroups=yes
ProtectClock=yes
ProtectHostname=yes
ProtectProc=invisible
RestrictSUIDSGID=yes
RestrictRealtime=yes
RestrictNamespaces=yes
LockPersonality=yes
CapabilityBoundingSet=
AmbientCapabilities=
SystemCallArchitectures=native
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6 AF_NETLINK

[Install]
WantedBy=multi-user.target
"""


def check_runs(rid):
    """Make sure the mcserver user can actually run the installed code (Fail otherwise)."""
    p = subprocess.run(["runuser", "-u", SYSTEM_USER, "--", f"{OPT}/releases/{rid}/run-service", "--check"],
                       capture_output=True, text=True, timeout=120, cwd="/")
    if p.returncode != 0 or "service ok" not in p.stdout:
        for line in (p.stdout + p.stderr).splitlines()[-15:]:
            say("    " + line)
        raise Fail(f"The {SYSTEM_USER} user can't run the installed code (see above).")
    say(f"  Checked: {SYSTEM_USER} can run it.")


def write_system_files():
    """The polkit rule, the portal's group and the systemd service."""
    if subprocess.run(["getent", "group", PORTAL_GROUP], capture_output=True).returncode != 0:
        run(["groupadd", "--system", PORTAL_GROUP])
    os.makedirs(os.path.dirname(POLICY_FILE), exist_ok=True)
    with open(POLICY_FILE, "w") as f:
        f.write(POLICY)
    os.chmod(POLICY_FILE, 0o644)
    with open(UNIT_FILE, "w") as f:
        f.write(UNIT_TEXT)
    os.chmod(UNIT_FILE, 0o644)
    run(["systemctl", "daemon-reload"])


def file_list(root):
    """{relative path: (kind, size, sha256 or link target)} of everything under root."""
    out = {}
    for dirpath, dirs, files in os.walk(root):
        for n in dirs + files:
            p = os.path.join(dirpath, n)
            rel = os.path.relpath(p, root)
            st = os.lstat(p)
            if stat.S_ISLNK(st.st_mode):
                out[rel] = ("link", 0, os.readlink(p))
            elif stat.S_ISDIR(st.st_mode):
                out[rel] = ("dir", 0, "")
            elif stat.S_ISREG(st.st_mode):
                h = hashlib.sha256()
                with open(p, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
                out[rel] = ("file", st.st_size, h.hexdigest())
    return out


def move_servers(owner_pw, sys_pw, items):
    """Copy each server into /var/lib/mc-server-manager/servers and check the copy file by file.
    Returns (new settings data, [(original, copy)]). Nothing is deleted here."""
    cfg = load_json(user_config(owner_pw), {}) or {}
    done = []
    try:
        for it in items:
            if not it["exists"]:
                say(f"  {it['name']}: its folder {it['from']} is missing; it is moved without files.")
                continue
            say(f"  Copying {it['name']} ({it['bytes'] / 1048576:.0f} MB) to {it['to']}…")
            shutil.copytree(it["from"], it["to"], symlinks=True)
            done.append((it["from"], it["to"]))
            say("  Checking every file of the copy…")
            a, b = file_list(it["from"]), file_list(it["to"])
            if a != b:
                bad = sorted(set(a) ^ set(b) | {k for k in a.keys() & b.keys() if a[k] != b[k]})[:5]
                raise Fail(f"The copy of {it['name']} doesn't match the original ({', '.join(bad)}).")
            say(f"  {len(a)} files and folders match.")
            for dirpath, dirs, files in os.walk(it["to"]):
                for n in dirs + files:
                    os.lchown(os.path.join(dirpath, n), sys_pw.pw_uid, sys_pw.pw_gid)
            os.chown(it["to"], sys_pw.pw_uid, sys_pw.pw_gid)
    except Exception:
        for _src, dst in done:
            shutil.rmtree(dst, ignore_errors=True)
        raise
    where = {it["id"]: it["to"] for it in items if it["exists"]}
    for s in cfg.get("servers", []):
        if s.get("id") in where:
            s["dir"] = where[s["id"]]
        if s.get("backup_dir"):
            say(f"  {s.get('name')}: its own backup folder {s['backup_dir']} can't be reached by the service; "
                "backups now go in the server's backups folder.")
            s["backup_dir"] = ""
    for k in ("selected", "tray", "resources_panel"):
        cfg.pop(k, None)
    return cfg, done


def install_caddy():
    """Add Caddy's official apt repository (its key's fingerprint checked) and install Caddy,
    switched off until the portal is turned on. Returns True if Caddy was already installed
    (then it is left as it was). A Caddy installed by an earlier try of this set-up counts as
    not installed before."""
    ours = os.path.exists(CADDY_LIST) or os.path.exists("/etc/caddy/Caddyfile.before-mc-server-manager")
    if shutil.which("caddy") and not ours:
        say("  Caddy is already installed; it is left as it is.")
        return True
    if not shutil.which("apt-get"):
        raise Fail("This system doesn't use apt, so Caddy can't be installed automatically. Install Caddy "
                   "from https://caddyserver.com/docs/install and run the set-up again.")
    if not shutil.which("gpg"):
        run(["apt-get", "install", "-y", "gnupg"])
    req = urllib.request.Request(CADDY_KEY_URL, headers={"User-Agent": "mc-server-manager-setup"})
    with urllib.request.urlopen(req, timeout=60) as r:
        key = r.read(1 << 20)
    with tempfile.TemporaryDirectory() as home:
        os.chmod(home, 0o700)
        p = subprocess.run(["gpg", "--homedir", home, "--batch", "--with-colons", "--show-keys"],
                           input=key, capture_output=True)
        fprs = [l.split(b":")[9].decode() for l in p.stdout.splitlines() if l.startswith(b"fpr:")]
        if not fprs or fprs[0] != CADDY_FPR:
            raise Fail("Caddy's signing key didn't have the expected fingerprint, so it wasn't trusted.")
        say(f"  Caddy's signing key checked: {CADDY_FPR}")
        p = subprocess.run(["gpg", "--homedir", home, "--batch", "--dearmor"], input=key, capture_output=True)
        if p.returncode != 0:
            raise Fail("Caddy's signing key couldn't be read.")
    with open(CADDY_KEYRING, "wb") as f:
        f.write(p.stdout)
    os.chmod(CADDY_KEYRING, 0o644)
    with open(CADDY_LIST, "w") as f:
        f.write(f"# Caddy web server (added by Overworldly)\n"
                f"deb [signed-by={CADDY_KEYRING}] {CADDY_REPO}\n")
    os.chmod(CADDY_LIST, 0o644)
    with open(CADDY_PIN, "w") as f:
        f.write("# Caddy from its own repository (added by Overworldly), ahead of older copies.\n"
                f"Package: caddy\nPin: origin {CADDY_ORIGIN}\nPin-Priority: 600\n")
    os.chmod(CADDY_PIN, 0o644)
    try:
        run(["apt-get", "update", "-o", f"Dir::Etc::sourcelist={CADDY_LIST}", "-o", "Dir::Etc::sourceparts=-",
             "-o", "APT::Get::List-Cleanup=0"])
        run(["apt-get", "install", "-y", "caddy"], env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))
        pol = subprocess.run(["apt-cache", "policy", "caddy"], capture_output=True, text=True).stdout
        installed = next((l.split(":", 1)[1].strip() for l in pol.splitlines() if l.strip().startswith("Installed:")), "")
        lines = pol.splitlines()
        mine = next((i for i, l in enumerate(lines) if l.strip().startswith("*** ")), None)
        if mine is None or CADDY_ORIGIN not in "".join(lines[mine + 1:mine + 3]):
            raise Fail(f"Caddy {installed} was installed, but not from Caddy's own repository.")
        say(f"  Caddy {installed} installed from Caddy's own repository.")
    except Fail:
        for f in (CADDY_LIST, CADDY_KEYRING, CADDY_PIN):
            if os.path.exists(f):
                os.remove(f)
        raise
    # off until the portal is turned on (the package starts it serving a welcome page on port 80)
    run(["systemctl", "disable", "--now", "caddy"], check=False)
    os.makedirs(CADDY_SITE_DIR, exist_ok=True)
    caddyfile = "/etc/caddy/Caddyfile"
    if os.path.exists(caddyfile) and not os.path.exists(caddyfile + ".before-mc-server-manager"):
        shutil.copy2(caddyfile, caddyfile + ".before-mc-server-manager")
    write_caddyfile()
    say("  Caddy is installed and switched off (the web portal isn't turned on yet).")
    return False


def write_caddyfile():
    """Caddy's main settings: no admin interface (nothing on this computer can reconfigure
    Caddy behind the app's back), no changes to the system's trusted certificates, nothing on
    port 80 (no HTTP redirects: only the portal's own port is opened), and the portal's site
    from its own file."""
    with open(CADDYFILE, "w") as f:
        f.write(f"{CADDY_MARK} The portal's site is in the file below once it's turned on.\n"
                "# The original file is kept as Caddyfile.before-mc-server-manager.\n"
                "{\n\tadmin off\n\tskip_install_trust\n\tauto_https disable_redirects\n}\n\n"
                f"import {CADDY_SITE_DIR}/*.caddy\n")
    os.chmod(CADDYFILE, 0o644)


def wait_for_service(expect):
    """Wait for the service to answer, and check it has the expected number of servers."""
    end = time.time() + 60
    while time.time() < end:
        if os.path.exists(SOCKET):
            try:
                hello = ask_service("hello")
                n = len(hello.get("servers", []))
                if n != expect:
                    raise Fail(f"The service has {n} servers, but {expect} were moved.")
                return hello
            except OSError:
                pass
        time.sleep(0.5)
    run(["journalctl", "-u", UNIT, "-n", "30", "--no-pager"], check=False)
    raise Fail("The service didn't start. Its log is above.")


def ask_service(name, params=None, who=None):
    """Ask the system service something (as root) and return the answer. who: the user name
    to put in the activity log for it."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(15)
    s.connect(SOCKET)
    calls = ([("service.identify", {"user": who})] if who else []) + [(name, params or {})]
    try:
        for i, (call, p) in enumerate(calls, 1):
            s.sendall((json.dumps({"id": i, "call": call, "params": p}) + "\n").encode())
        buf = b""
        while True:
            data = s.recv(65536)
            if not data:
                raise OSError("closed")
            buf += data
            while b"\n" in buf:
                line, buf = buf.split(b"\n", 1)
                msg = json.loads(line)
                if msg.get("id") in range(1, len(calls) + 1) and "progress" not in msg:
                    if not msg.get("ok"):
                        raise Fail(msg.get("error"))
                    if msg["id"] == len(calls):
                        return msg.get("value")
    finally:
        s.close()


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

def cmd_install(args):
    """Set everything up (see the module text)."""
    o = owner()
    steps = 8
    say(f"STEP 1/{steps}: Checking")
    if os.geteuid() != 0:
        raise Fail("This needs to run as root (the app uses pkexec).")
    if not os.path.isdir("/run/systemd/system"):
        raise Fail("This system doesn't use systemd, which the background service needs.")
    if os.path.exists(INSTALL_FILE):
        raise Fail("Remote access is already set up.")
    if user_service_running(o):
        raise Fail("The app's own background service is still running. Stop the servers and try again.")
    p = plan(o)
    need = sum(it["bytes"] for it in p["servers"])
    if need + 500 * 1048576 > p["free"]:
        raise Fail(f"Not enough disk space: {need / 1048576:.0f} MB is needed to copy the servers "
                   f"(plus 500 MB spare), {p['free'] / 1048576:.0f} MB is free.")
    for it in p["servers"]:
        say(f"  {it['name']}: {it['from']} → {it['to']}")

    say(f"STEP 2/{steps}: Creating the system user {SYSTEM_USER}")
    sys_pw = make_user()

    say(f"STEP 3/{steps}: Installing the app's code in {OPT}")
    rid = install_release(args.kind, args.source)
    check_runs(rid)

    say(f"STEP 4/{steps}: Writing the service, the password rule and the settings")
    os.makedirs(ETC, exist_ok=True)
    os.chmod(ETC, 0o755)
    info = {"format": 1, "owner_uids": [o.pw_uid], "owner_names": [o.pw_name], "release": rid,
            "kind": args.kind, "installed": time.strftime("%Y-%m-%dT%H:%M:%S"), "caddy_preinstalled": None,
            "portal": {"enabled": False}}
    write_system_files()

    say(f"STEP 5/{steps}: Copying and checking the servers")
    cfg, moved = move_servers(o, sys_pw, p["servers"])
    try:
        write_json(DATA + "/.config/mc-server-manager/servers.json", cfg, 0o600, sys_pw.pw_uid, sys_pw.pw_gid)
        grant_owner(o, sys_pw)

        say(f"STEP 6/{steps}: Installing Caddy (switched off for now)")
        try:
            info["caddy_preinstalled"] = install_caddy()
        except (Fail, OSError) as e:
            say(f"  Caddy wasn't installed: {e}")
            say("  Everything else works; Caddy is needed only when the web portal is turned on.")
        write_json(INSTALL_FILE, info, 0o644)

        say(f"STEP 7/{steps}: Starting the service")
        run(["systemctl", "enable", "--now", UNIT])
        hello = wait_for_service(len(cfg.get("servers", [])))
        say(f"  The service is running and has all {len(hello['servers'])} servers.")
    except BaseException:
        # undo, so the originals stay the only copies and the set-up can simply be tried again
        say("  Undoing: the copies are removed; your original servers are untouched.")
        run(["systemctl", "disable", "--now", UNIT], check=False)
        for _src, dst in moved:
            shutil.rmtree(dst, ignore_errors=True)
        for f in (INSTALL_FILE, DATA + "/.config/mc-server-manager/servers.json"):
            if os.path.exists(f):
                os.remove(f)
        raise

    say(f"STEP 8/{steps}: Removing the original server folders")
    for src, _dst in moved:
        shutil.rmtree(src)
        say(f"  Removed {src}")
    ucfg = user_config(o)
    if os.path.exists(ucfg):
        os.replace(ucfg, ucfg + ".moved-to-system")
    say("DONE: Remote access is set up. The servers now run as the system user "
        f"{SYSTEM_USER}. The web portal is off until you turn it on.")


def installed_by(o):
    """The install settings, if o is the user who set it up (Fail otherwise)."""
    if os.geteuid() != 0:
        raise Fail("This needs to run as root (the app uses pkexec).")
    info = load_json(INSTALL_FILE)
    if not info:
        raise Fail("Remote access isn't set up.")
    if o.pw_uid not in info.get("owner_uids", []):
        raise Fail("Only the user who set up remote access can change it.")
    return info


def cmd_update(args):
    """Put in a new version of the app's code and restart the service (servers are stopped
    safely and must be started again)."""
    info = installed_by(owner())
    say("STEP 1/2: Installing the new version")
    rid = install_release(args.kind, args.source)
    check_runs(rid)
    info.update(release=rid, kind=args.kind)
    write_json(INSTALL_FILE, info, 0o644)
    # This is the old version's code: the new version writes its own system files and restarts
    # the service (so what a new version needs, such as a new group, is always set up).
    sys.stdout.flush()
    new = os.path.join(OPT, "releases", rid, "app", "system.py")
    os.execv("/usr/bin/python3", ["/usr/bin/python3", "-I", new, "update-finish"])


def cmd_update_finish(_args):
    """The second half of an update, run by the new version's code: its system files, restart
    the service, then (if the portal is on) turn the portal on again with the new settings."""
    o = owner()
    info = installed_by(o)
    write_system_files()
    say("STEP 2/2: Restarting the service (running servers are stopped safely first)")
    run(["systemctl", "restart", UNIT])
    servers = len((load_json(DATA + "/.config/mc-server-manager/servers.json", {}) or {}).get("servers", []))
    wait_for_service(servers)
    portal = load_json(PORTAL_FILE, {}) or {}
    rid = (load_json(INSTALL_FILE, {}) or {}).get("release", "?")
    if portal.get("enabled"):
        say("  Turning the web portal on again:")
        try:
            portal_on(o, info, portal.get("port", DEFAULT_PORT), step_prefix="  Portal step")
        except Fail as e:
            say(f"DONE: Updated to version {rid}, but the web portal couldn't be turned on again ({e}). "
                "It's off; turn it on in ☰ → Remote Access….")
            return
    say(f"DONE: Updated to version {rid}.")


def caddyfile_is_ours_or_missing():
    """True if Caddy's main settings file is the app's own (or there isn't one)."""
    try:
        with open(CADDYFILE) as f:
            return f.read().startswith((CADDY_MARK,) + OLD_CADDY_MARKS)
    except FileNotFoundError:
        return True
    except OSError:
        return False


def cmd_uninstall(_args):
    """Take everything away again. The servers go back to the owner's home folder (copied,
    checked, then the system copies deleted) and Caddy is removed if this set-up installed it."""
    o = owner()
    info = installed_by(o)
    steps = 4
    say(f"STEP 1/{steps}: Stopping the service (running servers are stopped safely)")
    run(["systemctl", "disable", "--now", UNIT], check=False)

    say(f"STEP 2/{steps}: Giving the servers back to {o.pw_name}")
    cfg = load_json(DATA + "/.config/mc-server-manager/servers.json", {}) or {}
    home = os.path.join(o.pw_dir, "MinecraftServers")
    os.makedirs(home, exist_ok=True)
    os.chown(home, o.pw_uid, o.pw_gid)
    moved = []
    for s in cfg.get("servers", []):
        src = s.get("dir") or ""
        if not src.startswith(DATA + "/") or not os.path.isdir(src):
            continue
        dst, i = os.path.join(home, os.path.basename(src)), 2
        while os.path.exists(dst):
            dst, i = os.path.join(home, f"{os.path.basename(src)}-{i}"), i + 1
        say(f"  Copying {s.get('name')} to {dst}…")
        shutil.copytree(src, dst, symlinks=True)
        if file_list(src) != file_list(dst):
            shutil.rmtree(dst, ignore_errors=True)
            raise Fail(f"The copy of {s.get('name')} doesn't match; nothing was removed. The service is stopped; "
                       "run the removal again.")
        for dirpath, dirs, files in os.walk(dst):
            for n in dirs + files:
                p = os.path.join(dirpath, n)
                os.lchown(p, o.pw_uid, o.pw_gid)
        os.chown(dst, o.pw_uid, o.pw_gid)
        run(["setfacl", "-R", "-b", dst], check=False)
        s["dir"] = dst
        moved.append(src)
    ucfg = user_config(o)
    os.makedirs(os.path.dirname(ucfg), exist_ok=True)
    old = load_json(ucfg + ".moved-to-system", {}) or {}
    for k in ("selected", "tray", "resources_panel"):
        if k in old:
            cfg[k] = old[k]
    if os.path.exists(ucfg):
        os.replace(ucfg, ucfg + ".before-uninstall")
    write_json(ucfg, cfg, 0o600, o.pw_uid, o.pw_gid)
    if os.path.exists(ucfg + ".moved-to-system"):
        os.remove(ucfg + ".moved-to-system")

    say(f"STEP 3/{steps}: Removing Caddy and the portal's web settings")
    portal = load_json(PORTAL_FILE, {}) or {}
    if portal.get("enabled") and portal.get("port"):
        firewall(portal["port"], False)
    if info.get("caddy_preinstalled") is False:
        run(["systemctl", "disable", "--now", "caddy"], check=False)
    if info.get("caddy_preinstalled") is False and shutil.which("apt-get"):
        run(["apt-get", "remove", "-y", "caddy"], check=False, env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))
        for f in (CADDY_LIST, CADDY_KEYRING, CADDY_PIN):
            if os.path.exists(f):
                os.remove(f)
        orig = "/etc/caddy/Caddyfile.before-mc-server-manager"
        if os.path.exists(orig):
            os.replace(orig, "/etc/caddy/Caddyfile")
    shutil.rmtree(CADDY_SITE_DIR, ignore_errors=True)

    say(f"STEP 4/{steps}: Removing the service, the system user and the installed code")
    for f in (UNIT_FILE, POLICY_FILE):
        if os.path.exists(f):
            os.remove(f)
    run(["systemctl", "daemon-reload"], check=False)
    shutil.rmtree(ETC, ignore_errors=True)
    shutil.rmtree(DATA, ignore_errors=True)
    run(["userdel", SYSTEM_USER], check=False)
    run(["groupdel", PORTAL_GROUP], check=False)
    shutil.rmtree(OPT, ignore_errors=True)
    say(f"DONE: Remote access is removed. Your servers are back in {home}.")


# --------------------------------------------------------------------------
# The web portal
# --------------------------------------------------------------------------

def host_names():
    """The names and addresses the portal can be reached at: this computer's name on the home
    network (name.local), localhost, and its current home-network IPv4 addresses."""
    names = [socket.gethostname().split(".")[0].lower() + ".local", "localhost"]
    out = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"], capture_output=True, text=True).stdout
    for line in out.splitlines():
        parts = line.split()
        if "inet" in parts:
            ip = parts[parts.index("inet") + 1].split("/")[0]
            if ip.startswith(("10.", "192.168.")) or re.match(r"172\.(1[6-9]|2\d|3[01])\.", ip):
                names.append(ip)
    seen = []
    for n in names:
        if n not in seen and re.fullmatch(r"[a-z0-9.-]{1,253}", n):
            seen.append(n)
    return seen


def site_text(port, names):
    """The Caddy site for the portal."""
    addrs = ", ".join(f"https://{n}:{port}" for n in names)
    return f"""{CADDY_MARK} The web portal, turned on in the app (☰ → Remote Access…).
{addrs} {{
\ttls internal
\t# home network only
\t@outside not remote_ip private_ranges
\tabort @outside
\trequest_body {{
\t\tmax_size 1100MB
\t}}
\theader {{
\t\tStrict-Transport-Security "max-age=31536000"
\t\t-Server
\t}}
\treverse_proxy unix/{PORTAL_SOCKET} {{
\t\theader_up X-Real-IP {{remote_host}}
\t\tflush_interval -1
\t}}
}}
"""


# Like CADDY_MARK: no app name, and the labels older versions used are still removed.
FIREWALL_COMMENT = "mc-server-manager portal"
OLD_FIREWALL_COMMENTS = ("Worldkeeper portal", "Minecraft Server Manager portal")


def firewall(port, allow):
    """If the ufw firewall is on, let (or stop letting) the home network reach the portal."""
    if not shutil.which("ufw"):
        return
    st = subprocess.run(["ufw", "status"], capture_output=True, text=True).stdout
    if "Status: active" not in st:
        return
    for net in PRIVATE_NETS:
        rule = ["allow", "from", net, "to", "any", "port", str(port), "proto", "tcp", "comment"]
        # The rules older versions made are always removed, so they're replaced by these.
        for comment in OLD_FIREWALL_COMMENTS + (() if allow else (FIREWALL_COMMENT,)):
            run(["ufw", "delete"] + rule + [comment], check=False)
        if allow:
            run(["ufw"] + rule + [FIREWALL_COMMENT], check=False)


MAX_CERT = 64 * 1024


def copy_certificate(src, dest):
    """Copy Caddy's root certificate for the owner. Caddy's folder belongs to the caddy user, so
    the file is opened without following links, and only a small file of PEM certificates is
    copied: root never copies anything else to where everyone can read it."""
    try:
        fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as e:
        raise Fail(f"Caddy's certificate couldn't be read ({e}).") from None
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_CERT:
        os.close(fd)
        raise Fail("Caddy's certificate isn't a plain, small file, so it wasn't copied.")
    with os.fdopen(fd, "rb") as f:
        data = f.read(MAX_CERT + 1)
    text = data.decode("ascii", "replace")
    blocks = re.findall(r"-----BEGIN CERTIFICATE-----\r?\n[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE-----", text)
    if not blocks or re.sub(r"\s", "", "".join(blocks)) != re.sub(r"\s", "", text):
        raise Fail("Caddy's certificate isn't a certificate, so it wasn't copied.")
    tmp = dest + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.chmod(tmp, 0o644)
    os.replace(tmp, dest)


def check_portal(port):
    """Ask the portal for its page through Caddy, trusting only Caddy's own certificate."""
    import http.client
    import ssl
    ctx = ssl.create_default_context(cafile=PORTAL_CA)
    end = time.time() + 30
    err = None
    while time.time() < end:
        try:
            c = http.client.HTTPSConnection("localhost", port, context=ctx, timeout=10)
            c.request("GET", "/")
            r = c.getresponse()
            body = r.read(4096)
            if r.status == 200 and b"<html" in body.lower():
                return
            err = f"it answered {r.status}"
        except (OSError, ssl.SSLError, http.client.HTTPException) as e:
            err = str(e)
        time.sleep(1)
    run(["journalctl", "-u", "caddy", "-n", "20", "--no-pager"], check=False)
    raise Fail(f"The portal didn't answer through Caddy ({err}).")


def cmd_portal_on(args):
    """Turn the web portal on (or refresh its addresses)."""
    o = owner()
    info = installed_by(o)
    portal_on(o, info, args.port)


def portal_on(o, info, port, step_prefix="STEP"):
    """Caddy's site, the service starts answering, Caddy starts (with its certificate copied
    for the owner and the firewall opened to the home network), then a check that it all
    answers. If any of it fails, it's all turned off again, so it's never left half on."""
    if not 1024 <= port <= 65535:
        raise Fail("Choose a port from 1024 to 65535.")
    if not shutil.which("caddy"):
        raise Fail("Caddy isn't installed.")
    steps = 4
    say(f"{step_prefix} 1/{steps}: Writing Caddy's settings")
    old = load_json(PORTAL_FILE, {}) or {}
    if old.get("enabled") and old.get("port") and old.get("port") != port:
        firewall(old.get("port"), False)
    if caddyfile_is_ours_or_missing() or not info.get("caddy_preinstalled"):
        write_caddyfile()           # always the current version of the app's own settings
    else:
        with open(CADDYFILE) as f:
            if f"import {CADDY_SITE_DIR}/*.caddy" not in f.read():
                raise Fail(f"Caddy was already set up on this computer before, so its settings weren't changed. "
                           f"Add the line  import {CADDY_SITE_DIR}/*.caddy  to {CADDYFILE} and try again.")
    names = host_names()
    os.makedirs(CADDY_SITE_DIR, exist_ok=True)
    with open(CADDY_SITE_DIR + "/portal.caddy", "w") as f:
        f.write(site_text(port, names))
    os.chmod(CADDY_SITE_DIR + "/portal.caddy", 0o644)
    try:
        run(["caddy", "validate", "--config", CADDYFILE, "--adapter", "caddyfile"])
        write_json(PORTAL_FILE, {"enabled": True, "port": port, "names": names,
                                 "changed": time.strftime("%Y-%m-%dT%H:%M:%S")}, 0o644)

        say(f"{step_prefix} 2/{steps}: Starting the portal in the background service")
        try:
            if ask_service("portal.apply", who=o.pw_name) is not True:
                raise Fail("The background service couldn't start the portal (its log says why: "
                           "journalctl -u mc-server-manager).")
        except OSError:
            raise Fail("The background service isn't running.") from None

        say(f"{step_prefix} 3/{steps}: Starting Caddy")
        run(["usermod", "-a", "-G", PORTAL_GROUP, "caddy"])
        run(["systemctl", "enable", "caddy"])
        run(["systemctl", "restart", "caddy"])
        firewall(port, True)
        end = time.time() + 30
        while not os.path.exists(CADDY_CA) and time.time() < end:
            time.sleep(0.5)
        if not os.path.exists(CADDY_CA):
            raise Fail("Caddy didn't make its certificate.")
        copy_certificate(CADDY_CA, PORTAL_CA)

        say(f"{step_prefix} 4/{steps}: Checking the portal answers")
        check_portal(port)
    except Exception:
        say("  It didn't work, so the portal is turned off again.")
        portal_off(o, info, quiet=True)
        raise
    say("DONE: The portal is on at " + "  or  ".join(f"https://{n}:{port}" for n in names[:1] + names[2:3]))


def cmd_portal_off(_args):
    """Turn the web portal off."""
    o = owner()
    portal_off(o, installed_by(o))
    say("DONE: The portal is off.")


def portal_off(o, info, quiet=False):
    """Caddy stops (or, if it was there before, just drops the portal's site), the firewall
    closes the port again, and the service stops answering, signing everyone out."""
    old = load_json(PORTAL_FILE, {}) or {}
    if not quiet:
        say("STEP 1/2: Stopping Caddy")
    if os.path.exists(CADDY_SITE_DIR + "/portal.caddy"):
        os.remove(CADDY_SITE_DIR + "/portal.caddy")
    if info.get("caddy_preinstalled"):
        run(["systemctl", "restart", "caddy"], check=False)     # someone else's Caddy: just drop our site
    else:
        run(["systemctl", "disable", "--now", "caddy"], check=False)
    if old.get("port"):
        firewall(old["port"], False)
    write_json(PORTAL_FILE, dict(old, enabled=False, changed=time.strftime("%Y-%m-%dT%H:%M:%S")), 0o644)
    if not quiet:
        say("STEP 2/2: Stopping the portal in the background service")
    try:
        ask_service("portal.apply", who=o.pw_name)
    except (OSError, Fail):
        pass


# What the app may ask for through `call` (changes to portal users and settings, which need the
# owner's password each time)
CALL_PREFIXES = ("users.",)
MAX_CALL = 64 * 1024


def cmd_call(_args):
    """Pass one change to the service as root, after polkit asked for the owner's password.
    The request ({"call": name, "params": {...}}) comes on standard input, so nothing secret
    is on the command line; the answer is printed as a RESULT: line of JSON."""
    o = owner()
    installed_by(o)
    text = sys.stdin.read(MAX_CALL + 1)
    if len(text) > MAX_CALL:
        raise Fail("The request is too long.")
    try:
        req = json.loads(text or "null")
    except ValueError:
        raise Fail("Bad request.") from None
    if (not isinstance(req, dict) or not isinstance(req.get("call"), str)
            or not req["call"].startswith(CALL_PREFIXES) or not isinstance(req.get("params", {}), dict)):
        raise Fail("That can't be changed this way.")
    try:
        value = ask_service(req["call"], req.get("params", {}), who=o.pw_name)
    except OSError:
        raise Fail("The service isn't running.") from None
    print("RESULT: " + json.dumps(value), flush=True)


def cmd_check(_args):
    """Print what install would do, as JSON (no root needed)."""
    print(json.dumps(plan(owner())))


def main():
    """Parse the command line and run the command; exit code 1 with a message on failure."""
    ap = argparse.ArgumentParser(description="Set up remote access for Overworldly.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("install", "update"):
        p = sub.add_parser(name)
        p.add_argument("--kind", choices=("appimage", "source"), required=True)
        p.add_argument("--source", required=True)
    sub.add_parser("uninstall")
    sub.add_parser("update-finish")
    sub.add_parser("check")
    sub.add_parser("call")
    p = sub.add_parser("portal-on")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    sub.add_parser("portal-off")
    args = ap.parse_args()
    os.umask(0o022)
    try:
        {"install": cmd_install, "update": cmd_update, "update-finish": cmd_update_finish, "uninstall": cmd_uninstall, "check": cmd_check, "call": cmd_call,
         "portal-on": cmd_portal_on, "portal-off": cmd_portal_off}[args.cmd](args)
    except Fail as e:
        say(f"FAILED: {e}")
        return 1
    except Exception as e:  # noqa: BLE001 - report anything, in words
        import traceback
        traceback.print_exc(file=sys.stdout)
        say(f"FAILED: {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
