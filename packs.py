"""Data packs, behavior packs and resource packs for vanilla servers.

Java Edition
  * Data packs live in <world>/datapacks/ as a folder or a .zip with
    pack.mcmeta at its top. The server loads new ones when it starts and on
    /reload. A data pack turned off here is moved to
    <server>/datapacks-disabled/<world>/.
  * A Java server cannot hold a resource pack itself. It sends players a
    download link (server.properties: resource-pack, resource-pack-sha1), and
    only one pack. The packs are kept in <server>/resourcepacks/; the chosen
    one is either served over HTTP by this app or found at a link the user
    gives.

Bedrock Edition
  * Behavior packs (Bedrock's data packs) go unzipped in <server>/behavior_packs/,
    resource packs in <server>/resource_packs/. A world uses only the packs
    listed (header uuid + version from manifest.json) in its
    world_behavior_packs.json / world_resource_packs.json. The server sends
    resource packs to players itself. Changes apply after a restart.
"""

import contextlib
import gzip
import hashlib
import json
import os
import re
import shutil
import socket
import struct
import tempfile
import threading
import urllib.parse
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from gi.repository import Gio, GLib

DATAPACK, RESOURCE, BEHAVIOR = "datapack", "resource", "behavior"
KIND_LABEL = {DATAPACK: "data pack", RESOURCE: "resource pack", BEHAVIOR: "behavior pack"}
ARCHIVE_EXT = (".zip", ".mcpack", ".mcaddon")
JAVA_RP_MAX = 250 * 1024 * 1024  # clients refuse bigger server resource packs
DEFAULT_HOST_PORT = 25580
WORLD_PACK_FILES = ((BEHAVIOR, "world_behavior_packs.json"), (RESOURCE, "world_resource_packs.json"))


class PackError(Exception):
    pass


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------

def lan_ip():
    """This computer's address on the local network (no traffic is sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def file_sha1(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _clean_text(s):
    return re.sub(r"§.", "", str(s)).strip()


def _component_text(c):
    """Plain text of a Java text component (string, list or {"text": ...})."""
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "".join(_component_text(x) for x in c)
    if isinstance(c, dict):
        return _component_text(c.get("text", c.get("translate", ""))) + _component_text(c.get("extra", []))
    return ""


def _loads(data):
    """json.loads that also accepts the comments and trailing commas pack files often have."""
    text = data.decode("utf-8-sig", errors="replace") if isinstance(data, bytes) else data
    try:
        return json.loads(text)
    except ValueError:
        pass
    text = re.sub(r'("(?:\\.|[^"\\])*")|//[^\n]*|/\*.*?\*/', lambda m: m.group(1) or "", text, flags=re.S)
    text = re.sub(r",(\s*[}\]])", r"\1", text)
    return json.loads(text)


def safe_name(s, default="pack"):
    s = re.sub(r'[\x00-\x1f/\\:*?"<>|]+', "_", _clean_text(s)).strip(" .")
    return s[:80] or default


def remove_path(path):
    """Move a file or folder to the trash, or delete it if there is no trash."""
    try:
        Gio.File.new_for_path(path).trash(None)
        return
    except GLib.Error:
        pass
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.remove(path)


def _inside(path, folder):
    p, f = os.path.realpath(path), os.path.realpath(folder)
    return p == f or p.startswith(f + os.sep)


def _version_list(v):
    if isinstance(v, str):
        nums = re.findall(r"\d+", re.split(r"[-+]", v, maxsplit=1)[0])
    elif isinstance(v, list):
        nums = v
    else:
        nums = []
    out = [int(x) for x in nums[:3]]
    return out + [0] * (3 - len(out))


def _java_desc(path):
    try:
        if os.path.isdir(path):
            with open(os.path.join(path, "pack.mcmeta"), "rb") as f:
                data = f.read()
        else:
            with zipfile.ZipFile(path) as z:
                data = z.read("pack.mcmeta")
        return _clean_text(_component_text(_loads(data).get("pack", {}).get("description", "")))
    except (OSError, KeyError, ValueError, AttributeError, zipfile.BadZipFile):
        return ""


# --------------------------------------------------------------------------
# Finding packs in folders and archives
# --------------------------------------------------------------------------

class _DirSource:
    """A pack that is a folder on disk."""

    def __init__(self, path):
        self.path = os.path.normpath(path)
        self.label = os.path.basename(self.path)
        self.origin = self.path

    def exists(self, rel):
        return os.path.exists(os.path.join(self.path, rel))

    def read(self, rel):
        with open(os.path.join(self.path, rel), "rb") as f:
            return f.read()

    def copy_dir(self, dest):
        shutil.copytree(self.path, dest)

    def write_zip(self, dest):
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
            for base, dirs, files in os.walk(self.path):
                dirs.sort()
                for f in sorted(files):
                    full = os.path.join(base, f)
                    z.write(full, os.path.relpath(full, self.path).replace(os.sep, "/"))


class _ZipSource:
    """A pack inside an archive, rooted at `root` ('' = the archive's top)."""

    def __init__(self, zpath, z, root, label):
        self.zpath, self.z, self.root, self.label = zpath, z, root, label
        self.origin = zpath
        self.names = [n for n in z.namelist() if n.startswith(root)]

    @property
    def whole(self):
        return self.root == ""

    def exists(self, rel):
        full = (self.root + rel).rstrip("/")
        return any(n == full or n.startswith(full + "/") for n in self.names)

    def read(self, rel):
        return self.z.read(self.root + rel)

    def _members(self):
        for info in self.z.infolist():
            n = info.filename
            if info.is_dir() or not n.startswith(self.root):
                continue
            rel = n[len(self.root):].replace("\\", "/")
            if not rel or rel.startswith("/") or ".." in rel.split("/"):
                continue  # unsafe path inside the archive
            yield info, rel

    def copy_dir(self, dest):
        os.makedirs(dest)
        for info, rel in self._members():
            target = os.path.join(dest, *rel.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with self.z.open(info) as s, open(target, "wb") as d:
                shutil.copyfileobj(s, d)

    def write_zip(self, dest):
        if self.whole:
            shutil.copyfile(self.zpath, dest)
            return
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as out:
            for info, rel in self._members():
                with self.z.open(info) as s, out.open(rel, "w") as d:
                    shutil.copyfileobj(s, d)


def _find_roots(names, marker):
    roots = []
    for n in names:
        if n == marker or n.endswith("/" + marker):
            r = n[:-len(marker)]
            if "__MACOSX" not in r.split("/"):
                roots.append(r)
    roots.sort(key=len)
    out = []
    for r in roots:
        if not any(r.startswith(o) for o in out):  # skip anything inside a pack already found
            out.append(r)
    return out


def _wrong_edition_hint(has_other):
    return " It looks like a pack for the other edition." if has_other else ""


def _collect(paths, marker, stack, errors, depth=0):
    """Find every pack (a folder or archive root holding `marker`) in the given paths."""
    other = "manifest.json" if marker == "pack.mcmeta" else "pack.mcmeta"
    out = []
    for p in paths:
        name = os.path.basename(os.path.normpath(p))
        if os.path.isdir(p):
            if os.path.isfile(os.path.join(p, marker)):
                out.append(_DirSource(p))
                continue
            subs = []
            for k in sorted(os.listdir(p)):
                s = os.path.join(p, k)
                if k.startswith("."):
                    continue
                if (os.path.isdir(s) and os.path.isfile(os.path.join(s, marker))) or \
                        (os.path.isfile(s) and k.lower().endswith(ARCHIVE_EXT)):
                    subs.append(s)
            if subs and depth < 2:
                out += _collect(subs, marker, stack, errors, depth + 1)
            else:
                errors.append(f"{name}: no {marker} found, so it is not a pack folder."
                              + _wrong_edition_hint(os.path.isfile(os.path.join(p, other))))
        elif os.path.isfile(p):
            try:
                z = stack.enter_context(zipfile.ZipFile(p))
            except (zipfile.BadZipFile, OSError):
                errors.append(f"{name}: not a pack archive (expected .zip, .mcpack or .mcaddon).")
                continue
            names = z.namelist()
            base = os.path.splitext(name)[0]
            found = [_ZipSource(p, z, r, os.path.basename(r.rstrip("/")) or base)
                     for r in _find_roots(names, marker)]
            nested = [n for n in names if n.lower().endswith(ARCHIVE_EXT)
                      and not any(n.startswith(s.root) for s in found)]
            if nested and depth < 2:
                tmp = stack.enter_context(tempfile.TemporaryDirectory(prefix="mcsm-"))
                extracted = []
                for i, n in enumerate(nested):
                    d = os.path.join(tmp, str(i))
                    os.makedirs(d)
                    t = os.path.join(d, safe_name(os.path.basename(n)))
                    with z.open(n) as s, open(t, "wb") as f:
                        shutil.copyfileobj(s, f)
                    extracted.append(t)
                found += _collect(extracted, marker, stack, errors, depth + 1)
            if not found:
                errors.append(f"{name}: no {marker} inside, so it is not a pack for this server."
                              + _wrong_edition_hint(any(n.endswith(other) for n in names)))
            out += found
        else:
            errors.append(f"{name}: file not found.")
    return out


def _lang(src, s):
    """Resolve a Bedrock "pack.name"-style key through texts/en_US.lang."""
    s = str(s)
    if not re.fullmatch(r"[\w.]+\.[\w.]+", s):
        return _clean_text(s)
    for f in ("texts/en_US.lang", "texts/en_GB.lang"):
        try:
            text = src.read(f).decode("utf-8-sig", "replace")
        except (OSError, KeyError):
            continue
        for line in text.splitlines():
            k, sep, v = line.partition("=")
            if sep and k.strip() == s:
                return _clean_text(v.split("\t#")[0])
    return s


def _bedrock_manifest(src):
    m = _loads(src.read("manifest.json"))
    h = m["header"]
    types = {str(mod.get("type", "")).lower() for mod in m.get("modules", []) if isinstance(mod, dict)}
    if "resources" in types:
        kind = RESOURCE
    elif types & {"data", "script", "javascript"}:
        kind = BEHAVIOR
    else:
        kind = None
    return {
        "uuid": str(h["uuid"]).lower(),
        "version": _version_list(h.get("version", [1, 0, 0])),
        "name": _lang(src, h.get("name", "")) or src.label,
        "desc": _lang(src, h.get("description", "")),
        "kind": kind,
        "types": ", ".join(sorted(t for t in types if t)),
    }


# --------------------------------------------------------------------------
# level.dat (Java): the world's own record of enabled/disabled data packs
# --------------------------------------------------------------------------
# A minimal NBT reader/writer. Everything except compounds and lists is kept
# as raw bytes, so a file written back is byte-for-byte what was read, apart
# from the edits made. That is checked before anything is saved.

_NBT_FIXED = {1: 1, 2: 2, 3: 4, 4: 8, 5: 4, 6: 8}
_NBT_ARRAY = {7: 1, 11: 4, 12: 8}


def _nbt_read(b, p, t):
    if t in _NBT_FIXED:
        n = _NBT_FIXED[t]
        return b[p:p + n], p + n
    if t in _NBT_ARRAY:
        (n,) = struct.unpack_from(">i", b, p)
        end = p + 4 + n * _NBT_ARRAY[t]
        return b[p:end], end
    if t == 8:
        (n,) = struct.unpack_from(">H", b, p)
        return b[p + 2:p + 2 + n], p + 2 + n
    if t == 9:
        et = b[p]
        (n,) = struct.unpack_from(">i", b, p + 1)
        p += 5
        items = []
        for _ in range(n):
            v, p = _nbt_read(b, p, et)
            items.append(v)
        return [et, items], p
    if t == 10:
        entries = []
        while True:
            tt = b[p]
            p += 1
            if tt == 0:
                return entries, p
            name, p = _nbt_read(b, p, 8)
            v, p = _nbt_read(b, p, tt)
            entries.append([tt, name, v])
    raise ValueError(f"unknown NBT tag type {t}")


def _nbt_write(out, t, v):
    if t in _NBT_FIXED or t in _NBT_ARRAY:
        out += v
    elif t == 8:
        out += struct.pack(">H", len(v)) + v
    elif t == 9:
        et, items = v
        out += bytes([et]) + struct.pack(">i", len(items))
        for it in items:
            _nbt_write(out, et, it)
    elif t == 10:
        for tt, name, val in v:
            out.append(tt)
            _nbt_write(out, 8, name)
            _nbt_write(out, tt, val)
        out.append(0)


def _nbt_child(entries, name, t):
    for tt, n, v in entries:
        if tt == t and n == name.encode():
            return v
    return None


def sync_level_dat(world, present):
    """Make level.dat agree with the datapacks folder before the server starts.

    `present` is the set of pack names in <world>/datapacks. Removes "file/..."
    packs that are gone from Enabled (otherwise the server warns "Missing data
    pack"), and removes packs that are in the folder from Disabled (otherwise a
    pack turned off with /datapack disable stays off although it is switched
    on here). Minecraft's own packs are left alone. Returns messages to log.
    """
    path = os.path.join(world, "level.dat")
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "rb") as f:
            packed = f.read()
        raw = gzip.decompress(packed)
        if raw[0] != 10:
            raise ValueError("not an NBT compound")
        root_name, p = _nbt_read(raw, 1, 8)
        root, _ = _nbt_read(raw, p, 10)
        check = bytearray([10])
        _nbt_write(check, 8, root_name)
        _nbt_write(check, 10, root)
        if bytes(check) != raw:
            raise ValueError("it could not be read back exactly")
    except (OSError, EOFError, ValueError, IndexError, struct.error, gzip.BadGzipFile) as e:
        raise PackError(f"level.dat was left unchanged: {e}") from e
    data = _nbt_child(root, "Data", 10)
    dps = _nbt_child(data, "DataPacks", 10) if data is not None else None
    if dps is None:
        return []
    ids = {("file/" + n).encode() for n in present}
    msgs = []
    for key, drop, why in (
            ("Enabled", lambda s: s.startswith(b"file/") and s not in ids, "no longer in the datapacks folder"),
            ("Disabled", lambda s: s in ids, "switched on in the app")):
        lst = _nbt_child(dps, key, 9)
        if lst is None or lst[0] != 8:
            continue
        gone = [s for s in lst[1] if drop(s)]
        if gone:
            lst[1] = [s for s in lst[1] if not drop(s)]
            names = ", ".join(s.decode("utf-8", "replace")[5:] for s in gone)
            msgs.append(f"Updated level.dat: removed {names} from its {key.lower()} data packs ({why}).")
    if not msgs:
        return []
    out = bytearray([10])
    _nbt_write(out, 8, root_name)
    _nbt_write(out, 10, root)
    shutil.copy2(path, path + "_mcsm_backup")
    tmp = path + ".mcsm-tmp"
    with open(tmp, "wb") as f:
        f.write(gzip.compress(bytes(out)))
    os.replace(tmp, path)
    return msgs


# --------------------------------------------------------------------------
# Serving the Java resource pack
# --------------------------------------------------------------------------

class PackHost:
    """A tiny web server that hands out one resource pack file to players."""

    def __init__(self, path, route, port, log):
        self.path, self.route, self.port, self.log = path, route, port, log
        self.httpd = None

    def start(self):
        host = self

        class Handler(BaseHTTPRequestHandler):
            server_version = "MinecraftServerManager"

            def do_HEAD(self):
                self._serve(False)

            def do_GET(self):
                self._serve(True)

            def _serve(self, body):
                if urllib.parse.urlsplit(self.path).path != host.route:
                    self.send_error(404)
                    return
                try:
                    f = open(host.path, "rb")
                except OSError:
                    self.send_error(404)
                    return
                with f:
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(os.fstat(f.fileno()).st_size))
                    self.end_headers()
                    if body:
                        try:
                            shutil.copyfileobj(f, self.wfile)
                        except OSError:
                            return
                        host.log(f"Resource pack sent to {self.client_address[0]}.")

            def log_message(self, *_):
                pass

        self.httpd = ThreadingHTTPServer(("", self.port), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        httpd, self.httpd = self.httpd, None
        if httpd:
            def _down():
                httpd.shutdown()
                httpd.server_close()
            threading.Thread(target=_down, daemon=True).start()


# --------------------------------------------------------------------------
# Per-server pack management
# --------------------------------------------------------------------------

class PackManager:
    """Packs of one server. `ctrl` is its core.ServerController."""

    def __init__(self, ctrl):
        self.ctrl = ctrl

    @property
    def cfg(self):
        return self.ctrl.cfg

    @property
    def root(self):
        return self.ctrl.directory

    # ---- Java data packs -------------------------------------------------
    def datapack_dir(self):
        return os.path.join(self.ctrl.world_dir(), "datapacks")

    def disabled_dir(self):
        return os.path.join(self.root, "datapacks-disabled", os.path.basename(self.ctrl.world_dir()))

    def list_datapacks(self):
        out = []
        for enabled, d in ((True, self.datapack_dir()), (False, self.disabled_dir())):
            if not os.path.isdir(d):
                continue
            for n in os.listdir(d):
                p = os.path.join(d, n)
                if n.startswith("."):
                    continue
                if not ((os.path.isdir(p) and os.path.isfile(os.path.join(p, "pack.mcmeta")))
                        or (os.path.isfile(p) and n.lower().endswith(".zip"))):
                    continue
                out.append({"name": n, "path": p, "enabled": enabled, "desc": _java_desc(p),
                            "zip": os.path.isfile(p)})
        return sorted(out, key=lambda x: x["name"].lower())

    def sync_level_dat(self):
        present = {d["name"] for d in self.list_datapacks() if d["enabled"]}
        return sync_level_dat(self.ctrl.world_dir(), present)

    def set_datapack_enabled(self, item, on):
        dest_dir = self.datapack_dir() if on else self.disabled_dir()
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, item["name"])
        if os.path.lexists(dest):
            remove_path(dest)
        shutil.move(item["path"], dest)

    def _install_datapack(self, src):
        name = safe_name(src.label)
        whole_zip = isinstance(src, _ZipSource) and src.whole
        if whole_zip and not name.lower().endswith(".zip"):
            name += ".zip"
        was_off = os.path.lexists(os.path.join(self.disabled_dir(), name))
        target = self.disabled_dir() if was_off else self.datapack_dir()
        os.makedirs(target, exist_ok=True)
        tmp = os.path.join(target, f".{name}.part")
        if os.path.isdir(tmp):
            shutil.rmtree(tmp)
        if whole_zip:
            shutil.copyfile(src.zpath, tmp)
        else:
            src.copy_dir(tmp)
        for d in (self.datapack_dir(), self.disabled_dir()):  # replace an older copy
            old = os.path.join(d, name)
            if os.path.lexists(old):
                remove_path(old)
        os.replace(tmp, os.path.join(target, name))
        return name

    # ---- Java resource packs ---------------------------------------------
    def rp_dir(self):
        return os.path.join(self.root, "resourcepacks")

    def list_java_rps(self):
        d, active = self.rp_dir(), self.cfg.get("rp_active") or ""
        if not os.path.isdir(d):
            return []
        out = []
        for n in sorted(os.listdir(d), key=str.lower):
            p = os.path.join(d, n)
            if n.startswith(".") or not os.path.isfile(p) or not n.lower().endswith(".zip"):
                continue
            out.append({"name": n, "path": p, "desc": _java_desc(p), "size": os.path.getsize(p),
                        "active": n == active})
        return out

    def _install_java_rp(self, src):
        d = self.rp_dir()
        os.makedirs(d, exist_ok=True)
        base = safe_name(src.label)
        if base.lower().endswith(".zip"):
            base = base[:-4]
        name = base + ".zip"
        tmp = os.path.join(d, f".{name}.part")
        src.write_zip(tmp)
        os.replace(tmp, os.path.join(d, name))
        size = os.path.getsize(os.path.join(d, name))
        warn = None
        if size > JAVA_RP_MAX:
            warn = (f"{name} is {size // 1048576} MB. Minecraft refuses server resource packs "
                    "over 250 MB, so players will not get it.")
        return name, warn

    def host_port(self):
        return int(self.cfg.get("rp_port") or DEFAULT_HOST_PORT)

    def host_address(self):
        return (self.cfg.get("rp_address") or "").strip() or lan_ip()

    def prepare_java_rp(self, log):
        """Point server.properties at the chosen resource pack, start hosting it if needed.

        Returns (server.properties changes, PackHost or None). Called just before
        the server starts. Only touches resource-pack settings the app set itself.
        """
        cfg = self.cfg
        active = cfg.get("rp_active") or ""
        path = os.path.join(self.rp_dir(), active) if active else ""
        if active and not os.path.isfile(path):
            log(f"Resource pack {active} is missing from {self.rp_dir()}, so none is sent to players.")
            active = ""
        url, host = "", None
        if active:
            sha = file_sha1(path)
            if cfg.get("rp_mode", "host") == "host":
                port = self.host_port()
                route = f"/{sha[:16]}/{urllib.parse.quote(active)}"
                host = PackHost(path, route, port, log)
                try:
                    host.start()
                except OSError as e:
                    raise PackError(f"Could not share the resource pack on port {port} ({e.strerror or e}). "
                                    "Choose another port on the Packs tab.") from e
                url = f"http://{self.host_address()}:{port}{route}"
            else:
                url = (cfg.get("rp_url") or "").strip()
                if not url:
                    log("No download link is set for the resource pack, so none is sent to players.")
        if url:
            cfg["rp_managed"] = True
            log(f"Players will be offered resource pack {active} from {url}")
            return {"resource-pack": url, "resource-pack-sha1": sha}, host
        if cfg.get("rp_managed"):
            cfg["rp_managed"] = False
            return {"resource-pack": "", "resource-pack-sha1": ""}, None
        return {}, None

    # ---- Bedrock packs -----------------------------------------------------
    def bedrock_packs(self):
        return self.cfg.setdefault("bedrock_packs", [])

    def pack_dir(self, kind):
        return os.path.join(self.root, "behavior_packs" if kind == BEHAVIOR else "resource_packs")

    def bedrock_path(self, rec):
        return os.path.join(self.pack_dir(rec["kind"]), rec["folder"])

    def list_bedrock(self, kind):
        out = []
        for rec in self.cfg.get("bedrock_packs", []):
            if rec["kind"] == kind:
                out.append(dict(rec, missing=not os.path.isdir(self.bedrock_path(rec))))
        return out

    def _find_bedrock(self, uuid):
        return next((p for p in self.cfg.get("bedrock_packs", []) if p["uuid"] == uuid), None)

    def set_bedrock_enabled(self, uuid, on):
        rec = self._find_bedrock(uuid)
        if rec:
            rec["enabled"] = on
            self.sync_bedrock_world()

    def remove_bedrock(self, uuid):
        rec = self._find_bedrock(uuid)
        if not rec:
            return
        self.bedrock_packs().remove(rec)
        path = self.bedrock_path(rec)
        if os.path.lexists(path):
            remove_path(path)
        self.sync_bedrock_world(forget={uuid})

    def commit_bedrock(self, records):
        """Record packs from import_paths (main thread) and list them in the world."""
        packs = self.bedrock_packs()
        for r in records:
            packs[:] = [p for p in packs if p["uuid"] != r["uuid"]]
            packs.append(r)
        self.sync_bedrock_world()

    def sync_bedrock_world(self, forget=()):
        """Write the world's pack lists: our turned-on packs first, others kept as they were.

        `forget` holds uuids of packs just removed, whose entries must go too.
        """
        world = self.ctrl.world_dir()
        packs = self.cfg.get("bedrock_packs", [])
        for kind, fname in WORLD_PACK_FILES:
            path = os.path.join(world, fname)
            current = []
            if os.path.isfile(path):
                try:
                    with open(path, "rb") as f:
                        current = _loads(f.read())
                except ValueError as e:
                    raise PackError(f"{fname} in the world folder could not be read ({e}). "
                                    "Fix or delete it, then try again.") from e
                if not isinstance(current, list):
                    raise PackError(f"{fname} in the world folder is not a list of packs.")
            managed = {p["uuid"] for p in packs if p["kind"] == kind} | set(forget)
            ours = [{"pack_id": p["uuid"], "version": p["version"]} for p in packs
                    if p["kind"] == kind and p.get("enabled", True)
                    and os.path.isdir(self.bedrock_path(p))]
            others = [e for e in current
                      if not (isinstance(e, dict) and str(e.get("pack_id", "")).lower() in managed)]
            new = ours + others
            if new == current:
                continue
            os.makedirs(world, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(new, f, indent=2)
                f.write("\n")
            os.replace(tmp, path)

    def _import_bedrock(self, paths, stack):
        errors, added, records = [], [], []
        known = {p["uuid"]: dict(p) for p in self.cfg.get("bedrock_packs", [])}
        for src in _collect(paths, "manifest.json", stack, errors):
            try:
                info = _bedrock_manifest(src)
            except (KeyError, ValueError, TypeError, AttributeError) as e:
                errors.append(f"{src.label}: its manifest.json could not be read ({e}).")
                continue
            if info["kind"] is None:
                errors.append(f"{info['name']}: is a {info['types'] or 'unknown'} pack. Only behavior "
                              "packs and resource packs can be added to a server.")
                continue
            kind = info["kind"]
            pdir = self.pack_dir(kind)
            old = known.get(info["uuid"])
            if isinstance(src, _DirSource) and os.path.dirname(os.path.realpath(src.path)) == \
                    os.path.realpath(pdir):
                folder = os.path.basename(src.path)  # already in place: just register it
            else:
                folder = old["folder"] if old and old["kind"] == kind else \
                    f"{safe_name(info['name'])}_{info['uuid'][:8]}"
                os.makedirs(pdir, exist_ok=True)
                tmp = os.path.join(pdir, f".{folder}.part")
                if os.path.isdir(tmp):
                    shutil.rmtree(tmp)
                src.copy_dir(tmp)
                if old:
                    old_path = os.path.join(self.pack_dir(old["kind"]), old["folder"])
                    if os.path.lexists(old_path):
                        remove_path(old_path)
                dest = os.path.join(pdir, folder)
                if os.path.lexists(dest):
                    remove_path(dest)
                os.replace(tmp, dest)
            rec = {"uuid": info["uuid"], "version": info["version"], "kind": kind,
                   "name": info["name"], "desc": info["desc"], "folder": folder,
                   "enabled": old.get("enabled", True) if old else True}
            known[rec["uuid"]] = rec
            records.append(rec)
            added.append((kind, info["name"]))
        return added, errors, records

    def _import_java(self, paths, stack):
        errors, added = [], []
        own = (self.datapack_dir(), self.disabled_dir(), self.rp_dir())
        for src in _collect(paths, "pack.mcmeta", stack, errors):
            if any(_inside(src.origin, d) for d in own):
                errors.append(f"{src.label}: is already installed on this server.")
                continue
            try:
                has_data, has_assets = src.exists("data/"), src.exists("assets/")
                if not has_data and not has_assets:
                    errors.append(f"{src.label}: has neither a data folder (data pack) nor an "
                                  "assets folder (resource pack).")
                    continue
                if has_data:
                    added.append((DATAPACK, self._install_datapack(src)))
                if has_assets:
                    name, warn = self._install_java_rp(src)
                    added.append((RESOURCE, name))
                    if warn:
                        errors.append(warn)
            except (OSError, zipfile.BadZipFile, shutil.Error) as e:
                errors.append(f"{src.label}: could not be copied ({e}).")
        return added, errors, []

    # ---- both editions -----------------------------------------------------
    def import_paths(self, paths):
        """Copy packs into the server. Runs in a worker thread.

        Returns (added [(kind, name)], problems [str], bedrock records to
        pass to commit_bedrock on the main thread).
        """
        with contextlib.ExitStack() as stack:
            if self.ctrl.is_java:
                return self._import_java(paths, stack)
            return self._import_bedrock(paths, stack)
