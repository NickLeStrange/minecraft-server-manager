# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Backend for Overworldly.

Handles downloading/installing the official vanilla servers, running the
server process, tracking its state and online players, and reading/writing
server.properties. No GTK widgets live here; UI updates are delivered on the
GLib main loop through listener callbacks.
"""

import contextlib
import ctypes
import glob
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
import urllib.request
import zipfile
from collections import deque
from datetime import datetime

from gi.repository import GLib

import kits
import packs

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

CONFIG_DIR = os.path.join(GLib.get_user_config_dir(), "mc-server-manager")
CONFIG_FILE = os.path.join(CONFIG_DIR, "servers.json")
# Where new servers go (the system service sets MCSM_SERVERS_DIR to its own folder).
DEFAULT_SERVERS_DIR = os.environ.get("MCSM_SERVERS_DIR") or os.path.expanduser("~/MinecraftServers")

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64) MinecraftServerManager/1.0"
JAVA_MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
# Same source the official Bedrock download page uses for its links.
BEDROCK_LINKS_URL = "https://net-secondary.web.minecraft-services.net/api/v1.0/download/links"
EULA_URL = "https://aka.ms/MinecraftEULA"

DEFAULT_PORT = {"java": 25565, "bedrock": 19132}


class State:
    """The states a server can be in. The values are the words shown in the app's status pill."""
    STOPPED = "Stopped"
    STARTING = "Starting"
    RUNNING = "Running"
    STOPPING = "Stopping"
    RESTARTING = "Restarting"
    BUSY = "Working"  # installing / updating / backing up

    ACTIVE = (STARTING, RUNNING, STOPPING, RESTARTING)


def host_env():
    """The environment to give programs this app starts (Java, servers, the browser…).

    When the app runs from its AppImage, the AppImage's start script (packaging/AppRun) points
    variables such as GI_TYPELIB_PATH and XDG_DATA_DIRS at the libraries bundled inside it.
    Other programs must not see those: a browser or a server would load the wrong files. The
    script lists the variables it changed in MCSM_BUNDLE_VARS and keeps each original value in
    MCSM_ORIG_<name> (absent when the variable wasn't set). This undoes that. Run normally
    (not from the AppImage), it is just a copy of os.environ.
    """
    env = os.environ.copy()
    for name in env.pop("MCSM_BUNDLE_VARS", "").split():
        orig = env.pop("MCSM_ORIG_" + name, None)
        if orig is None:
            env.pop(name, None)
        else:
            env[name] = orig
    for name in ("APPDIR", "APPIMAGE", "ARGV0", "OWD"):   # set by the AppImage runtime
        env.pop(name, None)
    return env


def ui(fn, *args):
    """Run fn(*args) once on the GLib main loop (safe to call from threads)."""
    def _call():
        """Runs once on the main loop; returning False removes the idle callback."""
        fn(*args)
        return False
    GLib.idle_add(_call)


def run_async(fn, on_done=None, on_error=None):
    """Run fn in a worker thread, report the result/exception on the main loop."""
    def worker():
        """Runs in the worker thread and hands the result or the error back to the main loop."""
        try:
            res = fn()
        except Exception as e:  # noqa: BLE001 - reported to the UI
            if on_error:
                ui(on_error, e)
            return
        if on_done:
            ui(on_done, res)
    threading.Thread(target=worker, daemon=True).start()


# --------------------------------------------------------------------------
# Networking / installation
# --------------------------------------------------------------------------

def _open(url, timeout=30):
    """Open a URL with our User-Agent (some download servers refuse Python's default one)."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "*/*"})
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_json(url):
    """Download and parse a JSON document."""
    with _open(url) as r:
        return json.load(r)


def download(url, dest, progress=None, sha1=None):
    """Download url to dest, calling progress(done, total) as it goes.

    The file is written to dest + ".part" first and only renamed when complete (and, if sha1 is
    given, when its SHA-1 checksum matches), so a broken download never replaces a good file.
    """
    tmp = dest + ".part"
    h = hashlib.sha1()
    try:
        with _open(url, 60) as r, open(tmp, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                f.write(chunk)
                h.update(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
        if sha1 and h.hexdigest() != sha1:
            raise RuntimeError("Downloaded file failed its checksum check. Please try again.")
    except BaseException:
        with contextlib.suppress(OSError):   # don't leave a half-downloaded file behind
            os.remove(tmp)
        raise
    os.replace(tmp, dest)


def java_releases():
    """Return (latest_release_id, [(id, metadata_url), ...]) newest first."""
    d = fetch_json(JAVA_MANIFEST_URL)
    rel = [(v["id"], v["url"]) for v in d["versions"] if v["type"] == "release"]
    return d["latest"]["release"], rel


def bedrock_links():
    """Return {'release': url, 'preview': url} for the Linux Bedrock server."""
    d = fetch_json(BEDROCK_LINKS_URL)
    links = {l["downloadType"]: l["downloadUrl"] for l in d["result"]["links"]}
    out = {}
    if links.get("serverBedrockLinux"):
        out["release"] = links["serverBedrockLinux"]
    if links.get("serverBedrockPreviewLinux"):
        out["preview"] = links["serverBedrockPreviewLinux"]
    if not out:
        raise RuntimeError("Could not find the Bedrock Linux server download link.")
    return out


def version_key(v):
    """A version as numbers, to compare: "1.21.90.3" -> (1, 21, 90, 3)."""
    return tuple(int(x) for x in re.findall(r"\d+", str(v or "")))


def bedrock_version_from_url(url):
    """Read the version number from a Bedrock download link ("bedrock-server-1.21.0.3.zip")."""
    m = re.search(r"bedrock-server-([\d.]+)\.zip", url)
    return m.group(1) if m else "unknown"


def install_java(cfg, version_id, meta_url, progress, eula):
    """Download server.jar for the given version into cfg['dir']."""
    meta = fetch_json(meta_url)
    server = meta.get("downloads", {}).get("server")
    if not server:
        raise RuntimeError(f"Version {version_id} has no official server download.")
    os.makedirs(cfg["dir"], exist_ok=True)
    download(server["url"], os.path.join(cfg["dir"], "server.jar"), progress, server.get("sha1"))
    if eula:
        write_eula(cfg["dir"])
    cfg["version"] = version_id
    cfg["java_major"] = meta.get("javaVersion", {}).get("majorVersion")


# Bedrock settings files an update must not overwrite (the zip contains default copies). Files
# under config/ are kept too, the same files a backup counts as the server's settings.
BEDROCK_PRESERVE = {"server.properties", "allowlist.json", "permissions.json", "whitelist.json",
                    "packetlimitconfig.json"}


def install_bedrock(cfg, url, progress, update=False):
    """Download and extract the Bedrock server zip into cfg['dir'].

    On update, existing config files are kept and worlds are never touched
    (the official zip does not contain a worlds folder).
    """
    d = cfg["dir"]
    os.makedirs(d, exist_ok=True)
    zpath = os.path.join(d, ".bedrock-download.zip")
    download(url, zpath, progress)
    root = os.path.realpath(d)
    try:
        with zipfile.ZipFile(zpath) as z:
            for info in z.infolist():
                name = info.filename
                target = os.path.realpath(os.path.join(d, name))
                if not target.startswith(root + os.sep):
                    continue  # unsafe path inside the archive
                if update and os.path.exists(target) and (name in BEDROCK_PRESERVE or name.startswith("config/")):
                    continue
                if name.startswith("worlds/"):
                    continue
                z.extract(info, d)
    finally:
        os.remove(zpath)
    exe = os.path.join(d, "bedrock_server")
    if not os.path.isfile(exe):
        raise RuntimeError("The download did not contain bedrock_server.")
    os.chmod(exe, 0o755)
    cfg["version"] = bedrock_version_from_url(url)


def write_eula(directory):
    """Write eula.txt with eula=true. Only called after the user ticked the EULA box."""
    with open(os.path.join(directory, "eula.txt"), "w") as f:
        f.write("# Accepted via Overworldly (%s)\n" % EULA_URL)
        f.write("# %s\n" % datetime.now().strftime("%a %b %d %H:%M:%S %Y"))
        f.write("eula=true\n")


# --------------------------------------------------------------------------
# CPU and memory use (read from /proc)
# --------------------------------------------------------------------------

CPU_COUNT = os.cpu_count() or 1
_CLK_TCK = os.sysconf("SC_CLK_TCK")
_PAGE = os.sysconf("SC_PAGE_SIZE")
STATS_SECONDS = 300       # how much history the graphs show
STATS_INTERVAL = 2        # seconds between samples


def _process_tree(pid):
    """pid and all its descendants (the servers normally have none, but be safe)."""
    out, todo = [], [pid]
    while todo:
        p = todo.pop()
        out.append(p)
        try:
            for tid in os.listdir(f"/proc/{p}/task"):
                with open(f"/proc/{p}/task/{tid}/children") as f:
                    todo += [int(c) for c in f.read().split()]
        except OSError:
            pass
    return out


def process_usage(pid):
    """(cpu ticks used so far, resident memory in bytes) for a process and its children."""
    ticks = rss = 0
    for p in _process_tree(pid):
        try:
            with open(f"/proc/{p}/stat") as f:
                fields = f.read().rsplit(")", 1)[1].split()
            ticks += int(fields[11]) + int(fields[12])   # utime + stime
            with open(f"/proc/{p}/statm") as f:
                rss += int(f.read().split()[1]) * _PAGE
        except (OSError, IndexError, ValueError):
            pass
    return ticks, rss


def system_memory():
    """(total, used) memory of the computer in bytes. Used = total - available."""
    info = {}
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                info[k] = int(v.split()[0]) * 1024
    except (OSError, ValueError):
        return 0, 0
    total = info.get("MemTotal", 0)
    return total, total - info.get("MemAvailable", info.get("MemFree", 0))


def folder_size(path):
    """Total size in bytes of every file under path (links are not followed)."""
    total = 0
    stack = [path]
    while stack:
        try:
            it = os.scandir(stack.pop())
        except OSError:
            continue  # vanished or unreadable while the server writes
        with it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        total += e.stat(follow_symlinks=False).st_size
                except OSError:
                    pass
    return total


def fmt_bytes(n):
    """1 KiB = 1024 bytes. Shows KiB, then MiB, then GiB (and TiB) as the size grows."""
    if n < 1024:
        return f"{n} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        n /= 1024
        shown = f"{n:.0f}" if n >= 99.95 else f"{n:.1f}"
        if float(shown) < 1024 or unit == "TiB":  # 1023.97 MiB shows as 1.0 GiB, not 1024 MiB
            return f"{shown} {unit}"


def eula_accepted(directory):
    """True if eula.txt in this folder says eula=true."""
    try:
        with open(os.path.join(directory, "eula.txt")) as f:
            return any(l.strip().lower() == "eula=true" for l in f)
    except OSError:
        return False


# --------------------------------------------------------------------------
# Java runtime detection
# --------------------------------------------------------------------------

_java_cache = {}


def java_major(exe):
    """The major version of a Java executable (8, 17, 21, 25…), or None if it can't be run.

    Old Javas report "1.8.0_…" (meaning 8); newer ones report "21.0.2". Results are cached
    because running "java -version" takes a moment.
    """
    if exe in _java_cache:
        return _java_cache[exe]
    major = None
    try:
        out = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=15, env=host_env())
        m = re.search(r'version "(\d+)(?:\.(\d+))?', out.stderr + out.stdout)
        if m:
            major = int(m.group(1))
            if major == 1 and m.group(2):
                major = int(m.group(2))
    except (OSError, subprocess.SubprocessError):
        pass
    _java_cache[exe] = major
    return major


def find_java(required=None, preferred=None):
    """Return (path, major_version) of a suitable Java, or the best found, or (None, None)."""
    if preferred:
        return preferred, java_major(preferred)
    cands = []
    w = shutil.which("java")
    if w:
        cands.append(os.path.realpath(w))
    for p in sorted(glob.glob("/usr/lib/jvm/*/bin/java"), reverse=True):
        rp = os.path.realpath(p)
        if rp not in cands:
            cands.append(rp)
    best = (None, None)
    for exe in cands:
        m = java_major(exe)
        if m is None:
            continue
        if required is None or m >= required:
            return exe, m
        if best[1] is None or m > best[1]:
            best = (exe, m)
    return best


def clear_java_cache():
    """Forget the cached Java versions (after installing a new Java)."""
    _java_cache.clear()


# --------------------------------------------------------------------------
# server.properties
# --------------------------------------------------------------------------

def _junescape(s):
    r"""Undo Java .properties escaping: \t, \n, \:, \= and \uXXXX.

    Java writes non-ASCII characters (é, emoji) as \uXXXX, emoji as two of them (a surrogate
    pair), so those pairs are joined back into one character at the end.
    """
    out, i = [], 0
    while i < len(s):
        c = s[i]
        if c == "\\" and i + 1 < len(s):
            n = s[i + 1]
            if n == "u" and i + 6 <= len(s):
                try:
                    out.append(chr(int(s[i + 2:i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
            out.append({"t": "\t", "n": "\n", "r": "\r", "f": "\f"}.get(n, n))
            i += 2
            continue
        out.append(c)
        i += 1
    s = "".join(out)
    try:  # recombine 😀 style surrogate pairs
        s = s.encode("utf-16", "surrogatepass").decode("utf-16")
    except UnicodeError:
        pass
    return s


def _jescape(v):
    r"""Escape a value the way Java writes .properties files, so the server reads it back exactly.

    Backslashes and the separators :=#! get a backslash, and anything outside plain ASCII becomes
    \uXXXX (emoji become two of them).
    """
    out = []
    for i, ch in enumerate(v):
        o = ord(ch)
        if ch == "\\":
            out.append("\\\\")
        elif ch in ":=#!":
            out.append("\\" + ch)
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ch == " " and i == 0:
            out.append("\\ ")
        elif o < 0x20 or o > 0x7E:
            b = ch.encode("utf-16-be", "surrogatepass")
            for j in range(0, len(b), 2):
                out.append("\\u%04X" % int.from_bytes(b[j:j + 2], "big"))
        else:
            out.append(ch)
    return "".join(out)


def safe_level_name(name):
    """True if a world name (level-name) is a plain folder name: no folder separators, not "."
    or "..", so the world folder is always inside the server folder."""
    return (isinstance(name, str) and 0 < len(name) <= 100 and name not in (".", "..")
            and not re.search(r"[/\\\x00-\x1f]", name) and name == name.strip())


class PropertiesFile:
    """Reads/writes server.properties, keeping comments and line order intact."""

    def __init__(self, path, java):
        """path: the server.properties file. java: True for Java (escaped values), False for
        Bedrock.
        """
        self.path = path
        self.java = java
        self.load()

    def exists(self):
        """True if the file exists yet (a Java server creates it on its first start)."""
        return os.path.isfile(self.path)

    def load(self):
        """Read the file.

        Fills in: lines (the raw lines, kept so comments and order survive saving), values (key
        -> value), order (keys in file order), index (key -> line number) and desc (Bedrock only:
        the comment lines under each key, used as help text in the Settings tab).
        """
        self.lines, self.values, self.order, self.index, self.desc = [], {}, [], {}, {}
        self.mtime = None
        if not self.exists():
            return
        self.mtime = os.path.getmtime(self.path)
        with open(self.path, encoding="utf-8", errors="surrogateescape") as f:
            self.lines = f.read().splitlines()
        last = None
        for i, line in enumerate(self.lines):
            s = line.strip()
            if not s or s[0] in "#!":
                # Bedrock documents each key with comment lines right below it.
                if s and last and not self.java:
                    self.desc.setdefault(last, []).append(s.lstrip("#! ").strip())
                continue
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k, v = k.strip(), v.lstrip()
            if self.java:
                k, v = _junescape(k), _junescape(v)
            if k not in self.index:
                self.order.append(k)
            self.index[k] = i
            self.values[k] = v
            last = k

    def changed_on_disk(self):
        """True if something else (the server, an editor) changed the file since it was read."""
        cur = os.path.getmtime(self.path) if self.exists() else None
        return cur != self.mtime

    def get(self, key, default=None):
        """The value of a setting, or default if it isn't in the file."""
        return self.values.get(key, default)

    def save(self, changes):
        """Write the changed settings {key: value}, keeping every other line as it was.

        A copy of the old file is kept as server.properties.bak, and the new file is written to a
        temporary file first and then moved into place, so a crash can't leave a half-written
        file.
        """
        if self.exists():
            shutil.copy2(self.path, self.path + ".bak")
        for k, v in changes.items():
            enc = _jescape(v) if self.java else " ".join(v.splitlines())
            line = f"{k}={enc}"
            if k in self.index:
                self.lines[self.index[k]] = line
            else:
                self.lines.append(line)
                self.index[k] = len(self.lines) - 1
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8", errors="surrogateescape") as f:
            f.write("\n".join(self.lines) + "\n")
        os.replace(tmp, self.path)
        self.load()


# --------------------------------------------------------------------------
# App configuration (list of servers)
# --------------------------------------------------------------------------

class AppConfig:
    """The app's own settings file (~/.config/mc-server-manager/servers.json).

    data holds everything: "servers" (one dict per server, see new_server_cfg), "selected" (the
    server shown), "templates" (message templates, see schedule.py) and a few UI preferences.
    """
    def __init__(self):
        """Load the settings file, or start empty if it doesn't exist or can't be read."""
        self.data = {"servers": [], "selected": None}
        try:
            with open(CONFIG_FILE) as f:
                loaded = json.load(f)
            if isinstance(loaded, dict) and isinstance(loaded.get("servers", []), list):
                self.data.update(loaded)
        except (OSError, ValueError):
            pass

    @property
    def servers(self):
        """The list of server settings dicts."""
        return self.data["servers"]

    def save(self):
        """Write the settings file (to a temporary file first, then moved into place)."""
        os.makedirs(CONFIG_DIR, exist_ok=True)
        tmp = CONFIG_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f, indent=2)
        os.replace(tmp, CONFIG_FILE)


def new_server_cfg(sid, name, kind, directory, mem_max=2048):
    """The settings dict for a newly added server.

    kind is "java" or "bedrock"; directory is the server folder. mem_min/mem_max are the Java
    memory limits in MB, java_path an optional specific Java to use, and auto_restart restarts
    the server after a crash. Other modules add their own keys (packs, schedule, backups) later.
    """
    return {
        "id": sid, "name": name, "type": kind, "dir": directory, "version": "",
        "java_major": None, "mem_min": min(1024, mem_max), "mem_max": mem_max,
        "java_path": "", "auto_restart": True,
    }


# --------------------------------------------------------------------------
# Server process controller
# --------------------------------------------------------------------------

# The C library, used to call prctl() for the server process (see _child_setup).
_libc = None
try:
    _libc = ctypes.CDLL("libc.so.6", use_errno=True)
except OSError:
    pass


def _child_setup():
    """Runs in the server's process just before it starts (see the comment below)."""
    # If the manager dies unexpectedly, ask the server to shut down cleanly
    # (SIGTERM makes both servers save and exit) instead of leaving an
    # orphaned server nobody can control.
    if _libc is not None:
        _libc.prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG


# Patterns for the console lines that tell us what the server is doing.
# Java patterns are anchored to the start of the server's own log line, "[12:00:00] [Server
# thread/INFO]: ". Player chat is logged with that prefix too, but always continues with "<name>",
# "[Not Secure] <name>" or "* name", so a player can't fake an event by typing its text in chat.
_JAVA_INFO = r"^\[\d{2}:\d{2}:\d{2}\] \[[^\]<>]+/INFO\]: (?:System chat: )?"
RE_JAVA_DONE = re.compile(_JAVA_INFO + r"Done \(")
RE_JAVA_JOIN = re.compile(_JAVA_INFO + r"([A-Za-z0-9_.]{1,17}) joined the game$")
RE_JAVA_LEAVE = re.compile(_JAVA_INFO + r"([A-Za-z0-9_.]{1,17}) left the game$")
RE_JAVA_LIST = re.compile(_JAVA_INFO + r"There are (\d+) of a max of (\d+) players online:\s*(.*)$")
RE_JAVA_STOPPING = re.compile(_JAVA_INFO + r"Stopping (the )?server")
# Bedrock servers don't print chat to the console, so these can search the whole line.
RE_BED_DONE = re.compile(r"Server started\.")
RE_BED_JOIN = re.compile(r"Player connected: (.+?), xuid")
RE_BED_LEAVE = re.compile(r"Player disconnected: (.+?), xuid")
RE_BED_SPAWN = re.compile(r"Player Spawned: (.+?) xuid")
RE_BED_LIST = re.compile(r"There are (\d+)/(\d+) players online")


class ServerController:
    """Owns one server: its process, state, players and console log."""

    MAX_LOG = 5000
    STOP_TIMEOUT = 120  # seconds before a stuck server is force-killed

    def __init__(self, cfg, save_cfg):
        """cfg: this server's settings dict (from AppConfig). save_cfg: function that saves the app
        settings.
        """
        self.cfg = cfg
        self._save_cfg = save_cfg
        self.proc = None
        self.state = State.STOPPED
        self.players = []
        self.max_players = None
        self.started_at = None
        self.last_exit = None
        self.log_lines = deque(maxlen=self.MAX_LOG)
        self._listeners = []
        self._restart_pending = False
        self._between = None      # run between stopping and starting again (e.g. a backup)
        self.busy_label = None    # what the current run_busy job is doing ("Restoring backup")
        self._user_stop = False
        self._bedrock_list_names_next = False
        self._crash_times = deque(maxlen=5)
        self._kill_timer = None
        self._pack_host = None
        # Resource history for the graphs: (time, cpu % of the whole computer, memory bytes).
        self.stats = deque(maxlen=STATS_SECONDS // STATS_INTERVAL + 5)
        self._cpu_last = None
        self.packs = packs.PackManager(self)
        self._refresh_max_players()

    # ---- basic info ------------------------------------------------------
    @property
    def is_java(self):
        """True for a Java Edition server, False for Bedrock."""
        return self.cfg["type"] == "java"

    @property
    def directory(self):
        """The server folder."""
        return self.cfg["dir"]

    @property
    def props(self):
        """The server.properties file, read fresh each time (the server or the user may change it).
        """
        return PropertiesFile(os.path.join(self.directory, "server.properties"), self.is_java)

    def port(self):
        """The port players connect to (from server.properties, or the edition's default)."""
        p = self.props.get("server-port")
        return p or str(DEFAULT_PORT[self.cfg["type"]])

    def is_active(self):
        """True while the server process is starting, running, stopping or restarting."""
        return self.state in State.ACTIVE

    def _refresh_max_players(self):
        """Read max-players from server.properties (for the "2 / 10" players count)."""
        mp = self.props.get("max-players")
        if mp and mp.isdigit():
            self.max_players = int(mp)

    def required_java(self):
        """The Java version this server's Minecraft version needs (from Mojang's version info)."""
        try:
            return int(self.cfg.get("java_major") or 21)
        except (TypeError, ValueError):
            return 21

    def java(self):
        """(path, major version) of the Java to run this server with."""
        return find_java(self.required_java(), self.cfg.get("java_path") or None)

    # ---- listeners -------------------------------------------------------
    def connect(self, cb):
        """Register cb(controller, what, data) to hear about changes.

        what is one of: "state" (state changed), "log" (data = (text, tag), a console line),
        "players" (the online list changed), "joined" (data = player name), "progress" (data =
        (done, total, text) during downloads/backups) and "info" (settings like the version
        changed). All are delivered on the GLib main loop.
        """
        self._listeners.append(cb)

    def _emit(self, what, data=None):
        """Tell every listener about a change (see connect)."""
        for cb in list(self._listeners):
            cb(self, what, data)

    def _set_state(self, st):
        """Change the state and tell listeners (only if it actually changed)."""
        if st != self.state:
            self.state = st
            self._emit("state")

    def log(self, text, tag=None):
        """Add a line to this server's console. tag colours it: "warn", "error", "cmd" or "sys"."""
        self.log_lines.append((text, tag))
        self._emit("log", (text, tag))

    def info(self, text):
        """Add a message from the app itself to the console (shown in purple)."""
        self.log(f"[Manager] {text}", "sys")

    # ---- control ---------------------------------------------------------
    def check_ready(self):
        """Return an error message if the server can't be started, else None."""
        d = self.directory
        name = self.props.get("level-name")
        if name is not None and name != "" and not safe_level_name(name):
            return (f"The world name (level-name) “{name}” isn't a plain folder name, so the world "
                    "could end up outside the server folder. Change it in the Settings tab.")
        if self.is_java:
            if not os.path.isfile(os.path.join(d, "server.jar")):
                return f"server.jar not found in {d}"
            exe, major = self.java()
            if not exe:
                return f"Java {self.required_java()} or newer is not installed."
            if major is None or major < self.required_java():
                return (f"This server needs Java {self.required_java()} or newer, "
                        f"but only Java {major} was found ({exe}).")
            if not eula_accepted(d):
                return "The Minecraft EULA has not been accepted (eula.txt)."
        else:
            if not os.path.isfile(os.path.join(d, "bedrock_server")):
                return f"bedrock_server not found in {d}"
        return None

    def start(self, restarting=False):
        """Start the server process. Returns False if it can't (the reason is logged).

        restarting=True shows "Restarting" instead of "Starting" until the server is ready. The
        process gets its own session so a Ctrl+C in a terminal doesn't reach it, and its output
        is read line by line in a background thread (see _reader).
        """
        if self.proc is not None or self.state == State.BUSY:
            return False
        err = self.check_ready()
        if err:
            self.info("Cannot start: " + err)
            self._set_state(State.STOPPED)
            return False
        d = self.directory
        env = host_env()
        if self.is_java:
            exe, major = self.java()
            mem_max = int(self.cfg.get("mem_max", 2048))
            # Java refuses to start if the starting memory is more than the maximum.
            mem_min = min(int(self.cfg.get("mem_min", 1024)), mem_max)
            cmd = [exe, f"-Xms{mem_min}M", f"-Xmx{mem_max}M"]
            if major and major >= 24:
                # Java 24+ warns at every start that libraries bundled with the server
                # (JNA, JOML) use native access and sun.misc.Unsafe. Allow both quietly.
                # Older Java versions don't know these options and would refuse to start.
                cmd += ["--enable-native-access=ALL-UNNAMED", "--sun-misc-unsafe-memory-access=allow"]
            cmd += ["-jar", "server.jar", "nogui"]
        else:
            exe = os.path.join(d, "bedrock_server")
            if not os.access(exe, os.X_OK):
                os.chmod(exe, 0o755)
            cmd = [exe]
            env["LD_LIBRARY_PATH"] = d
        self.info("Starting: " + " ".join(cmd))
        if self.is_java and not self.props.exists():
            self.info("First start: the server will create server.properties and a new world. "
                      "A 'Failed to load properties' error below is expected this one time.")
        self._prepare_packs()
        try:
            self.proc = subprocess.Popen(
                cmd, cwd=d, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
                bufsize=1, start_new_session=True, preexec_fn=_child_setup)
        except OSError as e:
            self.proc = None
            self._stop_pack_host()
            self.info(f"Failed to start: {e}")
            self._set_state(State.STOPPED)
            return False
        self._user_stop = False
        self.players = []
        self._refresh_max_players()
        self.started_at = time.time()
        self._set_state(State.RESTARTING if restarting else State.STARTING)
        self._emit("players")
        threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()
        return True

    def send(self, command, echo=True):
        """Type a command into the server console (a leading "/" is removed).

        echo=True also shows it in the app's console. Returns False if the server isn't running.
        """
        # One command per call: a line break would make the server run a second command.
        command = " ".join(command.splitlines()).strip()
        if not command:
            return False
        if self.proc is None or self.proc.poll() is not None:
            self.info("The server is not running.")
            return False
        if command.startswith("/"):
            command = command[1:]
        try:
            self.proc.stdin.write(command + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError) as e:
            self.info(f"Could not send command: {e}")
            return False
        if echo:
            self.log("> " + command, "cmd")
        return True

    def stop(self):
        """Ask the server to save and stop (the "stop" command).

        If it hasn't exited after STOP_TIMEOUT seconds it is killed. Stopping while an automatic
        restart is waiting cancels that restart.
        """
        if self.proc is None:
            if self.state == State.RESTARTING:  # cancel a pending auto-restart
                self._set_state(State.STOPPED)
            return
        self._user_stop = True
        if not self._restart_pending:
            self._set_state(State.STOPPING)
        self.info("Stopping server…")
        if not self.send("stop", echo=False):
            self.proc.terminate()
        proc = self.proc
        if self._kill_timer:
            GLib.source_remove(self._kill_timer)
        self._kill_timer = GLib.timeout_add_seconds(self.STOP_TIMEOUT, self._force_kill, proc)

    def _force_kill(self, proc):
        """Kill a server that ignored "stop" for too long (timer callback)."""
        self._kill_timer = None
        if proc.poll() is None:
            self.info(f"Server did not stop within {self.STOP_TIMEOUT}s; killing it.")
            proc.kill()
        return False

    def kill(self):
        """Kill the server immediately, without saving. The last resort for a frozen server."""
        if self.proc and self.proc.poll() is None:
            self._user_stop = True
            self.info("Force-killing server process.")
            self.proc.kill()

    def restart(self, between=None):
        """Stop and start again. between(start) runs in between and must call start() when done."""
        if self.proc is None:
            self.start()
            return
        self._between = between
        self._restart_pending = True
        self._set_state(State.RESTARTING)
        self.stop()

    # ---- resource use ------------------------------------------------------
    def sample_stats(self, net=None):
        """Record CPU and memory use now (called every STATS_INTERVAL seconds). net: the server's
        network use (received/s, sent/s, received, sent), or None if it isn't known.

        A sample is (time.monotonic(), CPU %, memory, received/s, sent/s, received, sent)."""
        proc = self.proc
        if proc is None or proc.poll() is not None:
            self._cpu_last = None
            return None
        now = time.monotonic()
        ticks, rss = process_usage(proc.pid)
        last, self._cpu_last = self._cpu_last, (now, ticks, proc.pid)
        if not last or last[2] != proc.pid or now <= last[0]:
            return None  # need two readings to work out CPU use
        cpu = (ticks - last[1]) / _CLK_TCK / (now - last[0]) / CPU_COUNT * 100
        sample = (now, max(0.0, min(cpu, 100.0)), rss) + tuple(net or (None,) * 4)
        self.stats.append(sample)
        return sample

    def max_memory(self):
        """The Java maximum memory setting in bytes (None for Bedrock)."""
        return int(self.cfg.get("mem_max", 2048)) * 1048576 if self.is_java else None

    # ---- packs -----------------------------------------------------------
    def _prepare_packs(self):
        """Apply pack choices before the server starts (it reads them only at startup)."""
        try:
            self.write_kits()
            # packs made for another Minecraft version can stop the server starting: turned off
            # (unless the user turned them on anyway)
            for msg in self.packs.turn_off_mismatched():
                self.log("[Manager] " + msg, "warn")
            if not self.is_java:
                self.packs.sync_bedrock_world()
                self._save_cfg()
                return
            try:
                for msg in self.packs.sync_level_dat():
                    self.info(msg)
            except packs.PackError as e:
                self.info(f"Data packs: {e}")
            self._stop_pack_host()
            changes, self._pack_host = self.packs.prepare_java_rp(lambda m: ui(self.info, m))
            self._save_cfg()
            p = self.props
            if changes and any((p.get(k) or "") != v for k, v in changes.items()):
                p.save(changes)
        except (OSError, ValueError, packs.PackError) as e:
            self.info(f"Packs could not be set up: {e}")

    def write_kits(self):
        """Bring the world's kit data pack (Java) or the server's kit behavior pack (Bedrock) up to
        date with the kits (see kits.py). Returns True if it changed."""
        if not self.is_java:
            had = self.cfg.get("kit_token")
            changed = kits.write_bedrock(self.directory, self.world_dir(), self.cfg)
            if self.cfg.get("kit_token") != had:
                self._save_cfg()
            return changed
        fmt = (packs.server_formats(self.directory) or {}).get("data")
        return kits.write_pack(self.packs.datapack_dir(), self.cfg.get("kits") or [], fmt)

    def _stop_pack_host(self):
        """Stop the little web server that hands out the Java resource pack, if it runs."""
        if self._pack_host:
            self._pack_host.stop()
            self._pack_host = None

    # ---- process output --------------------------------------------------
    def _reader(self, proc):
        """Background thread: pass each output line to the main loop, then report the exit."""
        try:
            for line in proc.stdout:
                ui(self._on_line, line.rstrip("\r\n"))
        except (OSError, ValueError):
            pass
        code = proc.wait()
        ui(self._on_exit, proc, code)

    def _on_line(self, line):
        """Handle one line of server output: colour it, show it, and look for events in it."""
        if not self.is_java and "[mcsm-kits " in line:
            msg = kits.match_bedrock(line, self.cfg.get("kit_token"))
            if msg is not None:   # the kit script: answered by the app, which logs what happened
                return self._emit("kit_script", msg)
        if not self.is_java and kits.RE_SENT.match(line):
            return
        tag = None
        if "ERROR" in line or "Exception" in line or "FATAL" in line:
            tag = "error"
        elif "WARN" in line:
            tag = "warn"
        self.log(line, tag)
        if self.is_java:
            self._parse_java(line)
        else:
            self._parse_bedrock(line)

    def _became_ready(self):
        """The server says it has finished starting: mark it Running and ask for the player list."""
        if self._restart_pending or self._user_stop:
            return
        if self.state in (State.STARTING, State.RESTARTING):
            self.info("Server is up. Players can now connect on port %s." % self.port())
            self._set_state(State.RUNNING)
            self.send("list", echo=False)  # sync the player count with the server

    def _add_player(self, name):
        """Add a name to the online list (if it isn't there yet)."""
        if name not in self.players:
            self.players.append(name)
            self._emit("players")

    def _remove_player(self, name):
        """Remove a name from the online list."""
        if name in self.players:
            self.players.remove(name)
            self._emit("players")

    def _parse_java(self, line):
        """Look for Java server events in a console line: ready, joins, leaves, player list,
        stopping, and players asking for kits.
        """
        req = kits.match_request(line)
        if req:
            return self._emit("kit", req)
        if kits.RE_FAILED.match(line):
            return self._emit("kit_failed", line)
        if kits.RE_RELOADING.match(line):
            self._emit("kit_loading", None)
        if RE_JAVA_DONE.search(line):
            self._became_ready()
            return
        m = RE_JAVA_JOIN.search(line)
        if m:
            self._add_player(m.group(1))
            self._emit("joined", m.group(1))
            return
        m = RE_JAVA_LEAVE.search(line)
        if m:
            return self._remove_player(m.group(1))
        m = RE_JAVA_LIST.search(line)
        if m:
            self.max_players = int(m.group(2))
            names = [n.strip() for n in m.group(3).split(",") if n.strip()]
            self.players = names
            self._emit("players")
            return
        if RE_JAVA_STOPPING.search(line) and self.state == State.RUNNING and not self._restart_pending:
            self._set_state(State.STOPPING)

    def _parse_bedrock(self, line):
        """Look for Bedrock server events in a console line.

        Bedrock answers "list" with two lines: "There are N/M players online:" and then the
        names, so after the first line we remember to read the next one as the names.
        """
        if self._bedrock_list_names_next:
            self._bedrock_list_names_next = False
            if not line.startswith("["):
                self.players = [n.strip() for n in line.split(",") if n.strip()]
                self._emit("players")
                return
        if RE_BED_DONE.search(line):
            self._became_ready()
            return
        m = RE_BED_JOIN.search(line)
        if m:
            return self._add_player(m.group(1))
        m = RE_BED_SPAWN.search(line)
        if m:   # in the world now (on "connected" they are still loading and would miss messages)
            self._add_player(m.group(1))
            self._emit("joined", m.group(1))
            return
        m = RE_BED_LEAVE.search(line)
        if m:
            return self._remove_player(m.group(1))
        m = RE_BED_LIST.search(line)
        if m:
            self.max_players = int(m.group(2))
            if int(m.group(1)) == 0:
                self.players = []
                self._emit("players")
            else:
                self._bedrock_list_names_next = True
            return
        if "Quit correctly" in line or "Stopping server" in line:
            if self.state == State.RUNNING and not self._restart_pending:
                self._set_state(State.STOPPING)

    def _on_exit(self, proc, code):
        """The server process has ended (called on the main loop).

        Decides what happens next: start again for a restart (running the restart's "between"
        step, such as a backup, first), stay stopped, or, after a crash, restart automatically in
        5 seconds unless it has crashed 3 times in 10 minutes.
        """
        if proc is not self.proc:
            return
        if self._kill_timer:
            GLib.source_remove(self._kill_timer)
            self._kill_timer = None
        unexpected = not self._user_stop
        self.proc = None
        self._stop_pack_host()
        self.started_at = None
        self.last_exit = code
        self.players = []
        self._emit("players")
        self.info(f"Server process exited (code {code}).")
        if self._restart_pending:
            self._restart_pending = False
            between, self._between = self._between, None
            if between:
                between(lambda: self.start(restarting=True))
            else:
                self.start(restarting=True)
            return
        self._set_state(State.STOPPED)
        if unexpected and self.cfg.get("auto_restart", True):
            now = time.time()
            self._crash_times.append(now)
            recent = [t for t in self._crash_times if now - t < 600]
            if len(recent) >= 3:
                self.info("Server stopped unexpectedly 3 times in 10 minutes; "
                          "not restarting automatically. Check the log above.")
                return
            self.info("Server stopped unexpectedly; restarting in 5 seconds…")
            self._set_state(State.RESTARTING)

            def _again():
                """Start again after a crash, unless the user pressed Stop in the meantime."""
                if self.state == State.RESTARTING and self.proc is None:
                    if not self.start(restarting=True):
                        self._set_state(State.STOPPED)
                return False
            GLib.timeout_add_seconds(5, _again)

    # ---- maintenance (run while stopped) -------------------------------
    def run_busy(self, label, fn, on_done=None):
        """Run fn(progress_cb) in a thread while the server is marked busy."""
        if self.proc is not None or self.state == State.BUSY:
            return False
        self.busy_label = label
        self._set_state(State.BUSY)
        self.info(label + "…")
        last = [0.0]

        def progress(done, total):
            """Pass download/backup progress to the UI, at most twice a second."""
            now = time.time()
            if now - last[0] > 0.5 or done == total:
                last[0] = now
                pct = f"{done * 100 // total}%" if total else f"{done // 1048576} MB"
                ui(self._emit, "progress", (done, total, pct))

        def ok(res):
            """The job finished: back to Stopped, save settings, and report."""
            self._set_state(State.STOPPED)
            self._save_cfg()
            self.info(f"{label}: done. {res or ''}".strip())
            self._emit("info")
            if on_done:
                on_done(True, res)

        def fail(e):
            """The job failed: back to Stopped and report why."""
            self._set_state(State.STOPPED)
            self.info(f"{label} failed: {e}")
            if on_done:
                on_done(False, e)

        run_async(lambda: fn(progress), ok, fail)
        return True

    def world_dir(self):
        """The folder of the world the server uses (from level-name in server.properties)."""
        name = self.props.get("level-name") or ""
        if not safe_level_name(name):
            name = "world" if self.is_java else "Bedrock level"
        if self.is_java:
            return os.path.join(self.directory, name)
        return os.path.join(self.directory, "worlds", name)

    def installed_version(self):
        """The Minecraft version the server software is (for a Java folder that was added as it
        was, read from its server.jar), or None if it can't be told."""
        v = self.cfg.get("version")
        if self.is_java and (not v or v == "existing"):
            try:
                with zipfile.ZipFile(os.path.join(self.directory, "server.jar")) as z:
                    v = json.loads(z.read("version.json")).get("id")
            except (OSError, KeyError, ValueError, zipfile.BadZipFile):
                v = None
        return v if v and v != "existing" else None

    def check_update(self):
        """Is a newer official server out? Runs in a worker thread (it asks Mojang).

        Returns {"current", "latest", "newer", "channel", "java_required", "java_found"}: the
        version now and the newest one (Java: the newest release; Bedrock: the newest of the
        server's channel, preview if it runs a preview), and for Java the Java the newest needs
        and the newest Java found on the computer."""
        cur = self.installed_version()
        out = {"current": cur, "channel": "release", "java_required": None, "java_found": None}
        if self.is_java:
            latest, rel = java_releases()
            ids = [v for v, _ in rel]
            out["latest"] = latest
            out["newer"] = cur != latest and (cur not in ids or ids.index(cur) > ids.index(latest))
            try:
                meta = fetch_json(dict(rel)[latest])
                out["java_required"] = int(meta.get("javaVersion", {}).get("majorVersion") or 0) or None
            except (OSError, ValueError, KeyError, TypeError):
                pass
            if out["java_required"]:
                out["java_found"] = find_java(out["java_required"], self.cfg.get("java_path") or None)[1]
            return out
        links = bedrock_links()
        vers = {ch: bedrock_version_from_url(u) for ch, u in links.items()}
        preview = self.cfg.get("channel") == "preview" or (
            "preview" in vers and cur and version_key(cur) > version_key(vers.get("release", "0")))
        out["channel"] = "preview" if preview and "preview" in vers else "release"
        out["latest"] = vers[out["channel"]]
        out["newer"] = not cur or version_key(out["latest"]) > version_key(cur)
        return out

    def update_software(self, progress, expect=None):
        """Download and install the newest official server software (runs in a worker thread).

        Java: the newest release from Mojang's version list. Bedrock: the newest version of the
        server's channel (see check_update). Worlds and settings are kept. expect: the version
        the user agreed to; if a newer one came out since, nothing is installed. Returns a
        message for the user.
        """
        cfg = self.cfg
        info = self.check_update()
        latest = info["latest"]
        if expect and latest != expect:
            raise RuntimeError(f"Version {latest} came out since the check. Check again to update to it.")
        if not info["newer"]:
            return f"Already on the newest version ({latest})."
        if self.is_java:
            _latest, rel = java_releases()
            install_java(cfg, latest, dict(rel)[latest], progress, eula=False)
            return f"Updated to Java Edition {latest}."
        install_bedrock(cfg, bedrock_links()[info["channel"]], progress, update=True)
        if info["channel"] == "preview":
            cfg["channel"] = "preview"
        return f"Updated to Bedrock {latest}."
