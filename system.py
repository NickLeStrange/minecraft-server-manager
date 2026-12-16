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
import urllib.error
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
# Fedora, RHEL and its rebuilds (Rocky, AlmaLinux, CentOS Stream, Oracle Linux): Caddy's own
# RPM builds, from its group on Fedora's COPR build service (https://caddyserver.com/docs/install).
# Its signing key's fingerprint is checked here as well. (openSUSE uses its own Caddy package:
# Caddy's builds for it can't be installed there.)
CADDY_RPM_BASE = "https://download.copr.fedorainfracloud.org/results/@caddy/caddy/"
CADDY_RPM_KEY_URL = CADDY_RPM_BASE + "pubkey.gpg"
CADDY_RPM_FPR = "4A76F92FF6D40440F8FC4F36C52191B1D605147E"
CADDY_RPM_VENDOR = "Fedora Copr - group @caddy"
CADDY_RPM_KEY = "/etc/pki/rpm-gpg/RPM-GPG-KEY-caddy-copr"
CADDY_RPM_REPO_ID = "caddy-copr"
CADDY_RPM_REPO = f"/etc/yum.repos.d/{CADDY_RPM_REPO_ID}.repo"
CADDY_ZYPP_REPO = f"/etc/zypp/repos.d/{CADDY_RPM_REPO_ID}.repo"     # 1.10.0 added it on openSUSE
SUSE_VENDORS = ("openSUSE", "SUSE")
# SELinux (Fedora, RHEL, openSUSE): Caddy runs confined as httpd_t, and may only listen on web
# ports and connect to web sockets. This small module lets it reach the portal's socket, which
# the background service (an ordinary, unconfined system service) makes in /run.
SELINUX_MODULE = "mc_server_manager_portal"
SELINUX_RULES = (
    "; Lets Caddy (httpd_t) connect to the web portal's socket, which the background service\n"
    "; (unconfined_service_t) makes in /run/mc-server-manager/portal. Added by io.github.McServerManager.\n"
    "(allow httpd_t var_run_t (sock_file (getattr write)))\n"
    "(allow httpd_t unconfined_service_t (unix_stream_socket (connectto)))\n")
CADDY_SITE_DIR = "/etc/caddy/mc-server-manager"
CADDYFILE = "/etc/caddy/Caddyfile"
# The mark uses the app's ID, not its name, so it never has to change. Marks written by older
# versions (under the app's earlier names) are still recognised, so their set-ups can be updated
# and removed.
CADDY_MARK = "# Written by io.github.McServerManager."
OLD_CADDY_MARKS = ("# Written by Worldkeeper.", "# Written by Minecraft Server Manager.")
CADDY_CA = "/var/lib/caddy/.local/share/caddy/pki/authorities/local/root.crt"
CADDY_HOME = "/var/lib/caddy"
CADDY_AUTOSAVE = CADDY_HOME + "/.config/caddy/autosave.json"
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
    tool, why = caddy_source()
    return {"servers": out, "free": shutil.disk_usage(target).free, "installed": os.path.exists(INSTALL_FILE),
            "caddy_auto": tool is not None, "caddy_why": None if tool else why,
            "caddy": shutil.which("caddy") is not None}


def os_release():
    """/etc/os-release as a dict."""
    out = {}
    for path in ("/etc/os-release", "/usr/lib/os-release"):
        try:
            with open(path) as f:
                for line in f:
                    k, sep, v = line.strip().partition("=")
                    if sep and k and not k.startswith("#"):
                        out[k] = v.strip().strip('"').strip("'")
            return out
        except OSError:
            continue
    return out


def caddy_source(rel=None, arch=None):
    """How Caddy can be installed on this system: ("apt", None), ("dnf", build), where build
    names Caddy's RPM build that fits (e.g. fedora-44-x86_64), ("zypper", None) for openSUSE's
    own package, or (None, why) if it can't be installed automatically."""
    if shutil.which("apt-get"):
        return "apt", None
    rel = os_release() if rel is None else rel
    arch = arch or os.uname().machine
    name = rel.get("PRETTY_NAME") or rel.get("NAME") or "this system"
    if os.path.exists("/run/ostree-booted"):
        return None, f"{name} is an image-based system, where packages aren't installed one by one."
    ids = [rel.get("ID", "")] + rel.get("ID_LIKE", "").split()
    if any("suse" in i for i in ids):
        return ("zypper", None) if shutil.which("zypper") else (None, "zypper isn't installed.")
    if arch not in ("x86_64", "aarch64"):
        return None, f"Caddy's packages are made for x86_64 and aarch64 computers, not {arch}."
    platform = re.fullmatch(r"platform:(el|f)(\d+)", rel.get("PLATFORM_ID", ""))
    major = (rel.get("VERSION_ID") or "").split(".")[0]
    build = None
    if platform:            # Fedora (f44) or RHEL and its rebuilds (el9)
        build = ("epel" if platform.group(1) == "el" else "fedora") + f"-{platform.group(2)}-{arch}"
    elif major.isdigit() and ({"rhel", "centos"} & set(ids)):
        build = f"epel-{major}-{arch}"
    elif major.isdigit() and "fedora" in ids:
        build = f"fedora-{major}-{arch}"
    if build:
        return ("dnf", build) if shutil.which("dnf") else (None, "dnf isn't installed.")
    return None, f"Caddy can be installed automatically on Debian, Ubuntu, Fedora, RHEL and openSUSE " \
                 f"(and systems based on them), not {name}."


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


def caddy_ours():
    """True if Caddy's repository was added by this set-up (an earlier try of it, perhaps)."""
    return any(os.path.exists(f) for f in (CADDY_LIST, CADDY_RPM_REPO, CADDY_ZYPP_REPO)) \
        or os.path.exists(CADDYFILE + ".before-mc-server-manager")


def install_caddy():
    """Add Caddy's official repository (its signing key's fingerprint checked) and install Caddy,
    switched off until the portal is turned on. Returns True if Caddy was already installed
    (then it is left as it was). A Caddy installed by an earlier try of this set-up counts as
    not installed before."""
    if shutil.which("caddy") and not caddy_ours():
        say("  Caddy is already installed; it is left as it is.")
        return True
    tool, build = caddy_source()
    if tool is None:
        raise Fail(f"Caddy can't be installed automatically: {build} Install Caddy from "
                   "https://caddyserver.com/docs/install and turn the web portal on again.")
    if tool == "apt":
        install_caddy_apt()
    elif tool == "zypper":
        install_caddy_zypper()
    else:
        install_caddy_rpm(build)
    # off until the portal is turned on (the Debian package starts it serving a welcome page on port 80)
    run(["systemctl", "disable", "--now", "caddy"], check=False)
    os.makedirs(CADDY_SITE_DIR, exist_ok=True)
    keep_original_caddyfile()
    write_caddyfile()
    say("  Caddy is installed and switched off (the web portal isn't turned on yet).")
    return False


def fetch(url, limit=1 << 20):
    req = urllib.request.Request(url, headers={"User-Agent": "mc-server-manager-setup"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read(limit)


def checked_key(url, fpr, dearmor=False):
    """Download a signing key and make sure it is the one with this fingerprint (Fail otherwise).
    Returns the key as downloaded, or in binary form for apt."""
    key = fetch(url)
    with tempfile.TemporaryDirectory() as home:
        os.chmod(home, 0o700)
        p = subprocess.run(["gpg", "--homedir", home, "--batch", "--with-colons", "--show-keys"],
                           input=key, capture_output=True)
        fprs = [l.split(b":")[9].decode() for l in p.stdout.splitlines() if l.startswith(b"fpr:")]
        if not fprs or fprs[0] != fpr:
            raise Fail("Caddy's signing key didn't have the expected fingerprint, so it wasn't trusted.")
        say(f"  Caddy's signing key checked: {fpr}")
        if not dearmor:
            return key
        p = subprocess.run(["gpg", "--homedir", home, "--batch", "--dearmor"], input=key, capture_output=True)
        if p.returncode != 0:
            raise Fail("Caddy's signing key couldn't be read.")
        return p.stdout


def install_caddy_apt():
    """Debian, Ubuntu and systems based on them: Caddy's apt repository, ranked first for Caddy."""
    if not shutil.which("gpg"):
        run(["apt-get", "install", "-y", "gnupg"])
    key = checked_key(CADDY_KEY_URL, CADDY_FPR, dearmor=True)
    with open(CADDY_KEYRING, "wb") as f:
        f.write(key)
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
        remove_caddy_repo()
        raise


def installed_caddy():
    """(vendor, version) of the installed caddy package."""
    q = subprocess.run(["rpm", "-q", "--qf", "%{VENDOR}\\n%{VERSION}", "caddy"],
                       capture_output=True, text=True).stdout.splitlines()
    return tuple((q + ["", ""])[:2])


def install_caddy_zypper():
    """openSUSE (Tumbleweed, Slowroll and Leap): openSUSE's own Caddy package, from the system's
    own repositories (signed by openSUSE), checked afterwards to have come from there."""
    run(["zypper", "--non-interactive", "install", "caddy"])
    vendor, version = installed_caddy()
    if not vendor.startswith(SUSE_VENDORS):
        raise Fail(f"Caddy {version} was installed, but not from openSUSE's own repository ({vendor}).")
    say(f"  Caddy {version} installed from openSUSE's own repository.")


def rpm_repo_text(build):
    """The repository file for dnf. Its priority puts it
    ahead of the system's own copy of Caddy, if it has one; dnf skips it if it can't be reached,
    so the rest of the system's updates never wait on it."""
    return (f"# Caddy web server (added by Overworldly)\n"
            f"[{CADDY_RPM_REPO_ID}]\n"
            f"name=Caddy web server (Caddy's own packages)\n"
            f"baseurl={CADDY_RPM_BASE}{build}/\n"
            "type=rpm-md\nenabled=1\nautorefresh=1\npriority=10\nskip_if_unavailable=True\n"
            f"gpgcheck=1\nrepo_gpgcheck=0\ngpgkey=file://{CADDY_RPM_KEY}\n")


def install_caddy_rpm(build):
    """Fedora, RHEL and its rebuilds: Caddy's RPM repository. Its
    signing key is checked and imported first, so the package manager trusts only that key
    for it, and the package is checked afterwards to have come from there."""
    try:
        fetch(f"{CADDY_RPM_BASE}{build}/repodata/repomd.xml")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise Fail(f"Caddy's repository has no packages for this system ({build}).") from None
        raise Fail(f"Caddy's repository couldn't be reached ({e}). Check the internet connection and "
                   "try again.") from None
    except OSError as e:
        raise Fail(f"Caddy's repository couldn't be reached ({e}). Check the internet connection and "
                   "try again.") from None
    if not shutil.which("gpg"):
        raise Fail("gpg is needed to check Caddy's signing key; install gnupg2 and try again.")
    key = checked_key(CADDY_RPM_KEY_URL, CADDY_RPM_FPR)
    os.makedirs(os.path.dirname(CADDY_RPM_KEY), exist_ok=True)
    with open(CADDY_RPM_KEY, "wb") as f:
        f.write(key)
    os.chmod(CADDY_RPM_KEY, 0o644)
    os.makedirs(os.path.dirname(CADDY_RPM_REPO), exist_ok=True)
    with open(CADDY_RPM_REPO, "w") as f:
        f.write(rpm_repo_text(build))
    os.chmod(CADDY_RPM_REPO, 0o644)
    try:
        run(["rpm", "--import", CADDY_RPM_KEY])
        run(["dnf", "install", "-y", "caddy"])
        vendor, version = installed_caddy()
        if vendor != CADDY_RPM_VENDOR:
            raise Fail(f"Caddy {version} was installed, but not from Caddy's own repository.")
        say(f"  Caddy {version} installed from Caddy's own repository.")
    except Fail:
        remove_caddy_repo()
        raise


def remove_caddy_repo():
    """Take away Caddy's repository and signing key, if this set-up added them."""
    for f in (CADDY_LIST, CADDY_KEYRING, CADDY_PIN, CADDY_RPM_REPO, CADDY_ZYPP_REPO):
        if os.path.exists(f):
            os.remove(f)
    if os.path.exists(CADDY_RPM_KEY):
        os.remove(CADDY_RPM_KEY)
        if shutil.which("rpmkeys") and run(["rpmkeys", "--delete", CADDY_RPM_FPR.lower()], check=False).returncode == 0:
            return
        run(["rpm", "-e", "--allmatches", "gpg-pubkey-" + CADDY_RPM_FPR[-8:].lower()], check=False)


def remove_caddy():
    """Uninstall Caddy, which this set-up installed, with the package manager it came from,
    and what it leaves behind: its data (its own certificate authority, whose private key no
    one needs any more) and, for RPM packages, the settings files (the package's own original
    goes back for apt, which keeps settings files of removed packages)."""
    run(["systemctl", "disable", "--now", "caddy"], check=False)
    apt = os.path.exists(CADDY_LIST) and shutil.which("apt-get")
    if apt:
        run(["apt-get", "remove", "-y", "caddy"], check=False, env=dict(os.environ, DEBIAN_FRONTEND="noninteractive"))
    elif os.path.exists(CADDY_RPM_REPO) and shutil.which("dnf"):
        run(["dnf", "remove", "-y", "caddy"], check=False)
    elif shutil.which("zypper"):            # openSUSE's own package (no repository was added)
        run(["zypper", "--non-interactive", "remove", "caddy"], check=False)
    remove_caddy_repo()
    orig = CADDYFILE + ".before-mc-server-manager"
    if shutil.which("caddy"):
        say("  Caddy is still installed, so its settings and data are kept.")
        if os.path.exists(orig):
            os.replace(orig, CADDYFILE)
        return
    if apt and os.path.exists(orig):
        os.replace(orig, CADDYFILE)
    else:
        for f in (orig, CADDYFILE + ".rpmsave", CADDYFILE):
            if f == orig or caddyfile_is_ours_or_missing(f):
                if os.path.lexists(f):
                    os.remove(f)
        shutil.rmtree(CADDY_SITE_DIR, ignore_errors=True)
        try:
            os.rmdir(os.path.dirname(CADDYFILE))    # only if nothing else is left in it
        except OSError:
            pass
    shutil.rmtree(CADDY_HOME, ignore_errors=True)


def keep_original_caddyfile():
    """Before the app's Caddyfile first replaces another one, keep that as
    Caddyfile.before-mc-server-manager (put back when remote access is removed)."""
    orig = CADDYFILE + ".before-mc-server-manager"
    if os.path.exists(CADDYFILE) and not os.path.exists(orig) and not caddyfile_is_ours_or_missing():
        shutil.copy2(CADDYFILE, orig)


def write_caddyfile():
    """Caddy's main settings: no admin interface (nothing on this computer can reconfigure
    Caddy behind the app's back), no changes to the system's trusted certificates, nothing on
    port 80 (no HTTP redirects: only the portal's own port is opened), and the portal's site
    from its own file. Caddy never saves a copy of its settings to start from instead of this
    file (openSUSE starts it with --resume, which would prefer that copy). Only HTTP/1.1 and
    HTTP/2 are used: HTTP/3 would need the port open for UDP as well, which neither the
    firewall rules nor SELinux allow (Caddy wouldn't start)."""
    if os.path.lexists(CADDY_AUTOSAVE):
        os.remove(CADDY_AUTOSAVE)
    with open(CADDYFILE, "w") as f:
        f.write(f"{CADDY_MARK} The portal's site is in the file below once it's turned on.\n"
                "# The original file is kept as Caddyfile.before-mc-server-manager.\n"
                "{\n\tadmin off\n\tpersist_config off\n\tskip_install_trust\n\tauto_https disable_redirects\n"
                "\tservers {\n\t\tprotocols h1 h2\n\t}\n}\n\n"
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


def caddyfile_is_ours_or_missing(path=None):
    """True if Caddy's main settings file is the app's own (or there isn't one)."""
    try:
        with open(path or CADDYFILE) as f:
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
        remove_caddy()
    elif os.path.exists(CADDYFILE + ".before-mc-server-manager"):
        # a Caddy installed by hand after the set-up: it gets its own settings back and stays
        # off, as the portal left it (it's a package of yours; remove it if you like)
        run(["systemctl", "disable", "--now", "caddy"], check=False)
        os.replace(CADDYFILE + ".before-mc-server-manager", CADDYFILE)
    shutil.rmtree(CADDY_SITE_DIR, ignore_errors=True)
    selinux_portal(False)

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
    """If a firewall is on (ufw, or firewalld on Fedora, RHEL and openSUSE), let (or stop
    letting) the home network reach the portal."""
    firewall_ufw(port, allow)
    firewall_firewalld(port, allow)


def firewall_firewalld(port, allow):
    """firewalld: a rule for each home network in the default zone, both for now and for after
    a restart (without reloading firewalld, which would drop other programs' rules for now)."""
    if not shutil.which("firewall-cmd"):
        return
    if subprocess.run(["firewall-cmd", "--state"], capture_output=True).returncode != 0:
        return
    for net in PRIVATE_NETS:
        rule = f'rule family="ipv4" source address="{net}" port port="{int(port)}" protocol="tcp" accept'
        for when in ([], ["--permanent"]):
            run(["firewall-cmd"] + when + [("--add-rich-rule=" if allow else "--remove-rich-rule=") + rule],
                check=False)


def firewall_ufw(port, allow):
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


def selinux_on():
    """True if SELinux is on (Fedora, RHEL and openSUSE have it on by default)."""
    return bool(shutil.which("selinuxenabled")) and subprocess.run(["selinuxenabled"]).returncode == 0


def selinux_portal(allow):
    """With SELinux on, Caddy may reach the portal's socket only with the app's small policy
    module (SELINUX_RULES); it's added when the portal is turned on and taken away with the
    set-up. Without SELinux, nothing is done."""
    if not shutil.which("semodule"):
        return
    have = SELINUX_MODULE in subprocess.run(["semodule", "-l"], capture_output=True, text=True).stdout.split()
    if allow and not have and selinux_on():
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, SELINUX_MODULE + ".cil")
            with open(path, "w") as f:
                f.write(SELINUX_RULES)
            os.chmod(d, 0o755)
            os.chmod(path, 0o644)
            say("  Letting Caddy reach the portal under SELinux (this takes a moment)")
            if run(["semodule", "-i", path], check=False).returncode != 0:
                say("  SELinux's rules couldn't be added; if the portal doesn't answer, its log says why.")
    elif not allow and have:
        run(["semodule", "-r", SELINUX_MODULE], check=False)


def selinux_port(port):
    """With SELinux on, Caddy may only listen on web ports. 8443 is one already; another port
    is labelled as a web port while the portal uses it (Fail if it can't be). Returns the port
    if it was labelled here (so it's unlabelled again when the portal stops using it)."""
    if not selinux_on():
        return None
    port = int(port)
    have = selinux_web_ports()
    if have is None:
        if port != DEFAULT_PORT:
            raise Fail(f"SELinux lets Caddy use port {DEFAULT_PORT}, but port {port} would need the semanage "
                       "tool (policycoreutils-python-utils). Use port 8443, or install it and try again.")
        return None
    if port in have:
        return None
    if run(["semanage", "port", "-a", "-t", "http_port_t", "-p", "tcp", str(port)], check=False).returncode != 0:
        raise Fail(f"SELinux keeps port {port} for another program. Choose another port, such as 8443.")
    return port


def selinux_port_free(port):
    """Take away the web port label selinux_port gave a port."""
    if port and shutil.which("semanage"):
        run(["semanage", "port", "-d", "-t", "http_port_t", "-p", "tcp", str(int(port))], check=False)


def selinux_web_ports():
    """The TCP ports SELinux counts as web ports (http_port_t), or None without semanage."""
    if not shutil.which("semanage"):
        return None
    out = subprocess.run(["semanage", "port", "-l"], capture_output=True, text=True).stdout
    return parse_port_list(out, "http_port_t")


def parse_port_list(text, kind):
    """The TCP ports of one SELinux port type, from `semanage port -l`."""
    ports = set()
    for line in text.splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0] == kind and parts[1] == "tcp":
            for item in parts[2].split(","):
                lo, _, hi = item.strip().partition("-")
                if lo.isdigit():
                    ports.update(range(int(lo), int(hi or lo) + 1))
    return ports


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
        # Caddy couldn't be installed when remote access was set up (or was removed since)
        say("  Caddy isn't installed, so it's installed first.")
        info["caddy_preinstalled"] = install_caddy()
        write_json(INSTALL_FILE, info, 0o644)
    steps = 4
    say(f"{step_prefix} 1/{steps}: Writing Caddy's settings")
    old = load_json(PORTAL_FILE, {}) or {}
    if old.get("enabled") and old.get("port") and old.get("port") != port:
        firewall(old.get("port"), False)
    labelled = old.get("selinux_port")
    if labelled and labelled != port:
        selinux_port_free(labelled)
        labelled = None
    if caddyfile_is_ours_or_missing() or not info.get("caddy_preinstalled"):
        # always the current version of the app's own settings (a Caddy installed by hand after
        # the set-up, where the app couldn't install it, is the portal's too: its file is kept)
        keep_original_caddyfile()
        write_caddyfile()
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
        labelled = selinux_port(port) or labelled
        write_json(PORTAL_FILE, {"enabled": True, "port": port, "names": names, "selinux_port": labelled,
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
        selinux_portal(True)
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
    selinux_port_free(old.get("selinux_port"))
    write_json(PORTAL_FILE, dict(old, enabled=False, selinux_port=None,
                                 changed=time.strftime("%Y-%m-%dT%H:%M:%S")), 0o644)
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
