# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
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

import kits

# The kinds of pack, as stored in the settings and shown in the app.
DATAPACK, RESOURCE, BEHAVIOR = "datapack", "resource", "behavior"
KIND_LABEL = {DATAPACK: "data pack", RESOURCE: "resource pack", BEHAVIOR: "behavior pack"}
ARCHIVE_EXT = (".zip", ".mcpack", ".mcaddon")
JAVA_RP_MAX = 250 * 1024 * 1024  # clients refuse bigger server resource packs
# An archive may unpack to at most this much (and this many files), so a small "zip bomb" can't
# fill the disk
UNPACKED_MAX = 4 * 1024 * 1024 * 1024
FILES_MAX = 100000
DEFAULT_HOST_PORT = 25580
WORLD_PACK_FILES = ((BEHAVIOR, "world_behavior_packs.json"), (RESOURCE, "world_resource_packs.json"))


class PackError(Exception):
    """A problem with a pack the user should be told about (the message is shown as is)."""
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
    """The SHA-1 checksum of a file as hex. Java servers send it with the resource pack link."""
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _clean_text(s):
    """Remove Minecraft § formatting codes (like §a for green) from text."""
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
    """Make a string safe to use as a file or folder name (no slashes or other special characters).
    """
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


def _clear(path):
    """Delete a leftover file or folder at path (a half-finished copy from an earlier attempt)."""
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.remove(path)


def _inside(path, folder):
    """True if path is the folder itself or somewhere inside it (after following links)."""
    p, f = os.path.realpath(path), os.path.realpath(folder)
    return p == f or p.startswith(f + os.sep)


def _version_list(v):
    """A pack version as [major, minor, patch] from "1.2.3" or [1, 2, 3]. Missing parts become 0."""
    if isinstance(v, str):
        nums = re.findall(r"\d+", re.split(r"[-+]", v, maxsplit=1)[0])
    elif isinstance(v, list):
        nums = v
    else:
        nums = []
    out = [int(x) for x in nums[:3]]
    return out + [0] * (3 - len(out))


def _java_mcmeta(path):
    """The "pack" part of a Java pack's pack.mcmeta (folder or zip), or {} if unreadable."""
    try:
        if os.path.isdir(path):
            with open(os.path.join(path, "pack.mcmeta"), "rb") as f:
                data = f.read()
        else:
            with zipfile.ZipFile(path) as z:
                data = z.read("pack.mcmeta")
        pack = _loads(data).get("pack", {})
        return pack if isinstance(pack, dict) else {}
    except (OSError, KeyError, ValueError, AttributeError, zipfile.BadZipFile):
        return {}


def _java_desc(path):
    """The description from a Java pack's pack.mcmeta (folder or zip), as plain text. "" if
    unreadable.
    """
    try:
        return _clean_text(_component_text(_java_mcmeta(path).get("description", "")))
    except (ValueError, AttributeError):
        return ""


# --------------------------------------------------------------------------
# Is a pack made for this server's version?
# --------------------------------------------------------------------------
# Java packs say which "pack formats" they work with (pack.mcmeta), and the server's server.jar
# says which format it needs (version.json). A pack made for another version can stop the server
# starting ("Failed to load datapacks"), so such packs are turned off until the user turns them
# on anyway. Bedrock packs say the oldest game version they need (min_engine_version).

_FORMATS = {}       # server.jar path -> ((mtime, size), formats)
_TOP = 1 << 30      # "any minor version"


def server_formats(directory):
    """The pack formats a Java server needs, from its server.jar: {"data": (major, minor),
    "resource": (major, minor)}, or None if it can't be told (no server.jar, or an old one)."""
    jar = os.path.join(directory, "server.jar")
    try:
        st = os.stat(jar)
    except OSError:
        return None
    key = (st.st_mtime, st.st_size)
    hit = _FORMATS.get(jar)
    if hit and hit[0] == key:
        return hit[1]
    out = None
    try:
        with zipfile.ZipFile(jar) as z:
            pv = json.loads(z.read("version.json")).get("pack_version")
        if isinstance(pv, int):
            out = {"data": (pv, 0), "resource": (pv, 0)}
        elif isinstance(pv, dict):
            if "data_major" in pv:          # 1.21.9 and later: major and minor
                out = {"data": (int(pv["data_major"]), int(pv.get("data_minor", 0))),
                       "resource": (int(pv["resource_major"]), int(pv.get("resource_minor", 0)))}
            elif "data" in pv:              # 1.18 to 1.21.8
                out = {"data": (int(pv["data"]), 0), "resource": (int(pv["resource"]), 0)}
    except (OSError, KeyError, ValueError, TypeError, zipfile.BadZipFile):
        out = None
    _FORMATS[jar] = (key, out)
    return out


def _fmt(v, top=False):
    """A format from pack.mcmeta (a number, or [major, minor]) as (major, minor). As a top limit
    a plain number means any minor version of it."""
    if isinstance(v, bool):
        raise ValueError("not a format")
    if isinstance(v, (int, float)):
        return (int(v), _TOP if top else 0)
    if isinstance(v, list) and v and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in v):
        return (int(v[0]), int(v[1]) if len(v) > 1 else (_TOP if top else 0))
    raise ValueError("not a format")


def pack_formats(pack):
    """The formats a Java pack works with, from its pack.mcmeta "pack" part: (lowest, highest)
    as (major, minor) pairs, or None if it doesn't say."""
    try:
        if "min_format" in pack or "max_format" in pack:        # 1.21.9 and later
            lo = _fmt(pack["min_format"]) if "min_format" in pack else None
            hi = _fmt(pack["max_format"], top=True) if "max_format" in pack else None
            if lo is None or hi is None:
                base = pack_formats({k: v for k, v in pack.items() if k not in ("min_format", "max_format")})
                if base is None:
                    return None
                lo, hi = lo or base[0], hi or base[1]
            return lo, hi
        sf = pack.get("supported_formats")
        if sf is not None:
            if isinstance(sf, dict):
                return _fmt(sf["min_inclusive"]), _fmt(sf["max_inclusive"], top=True)
            if isinstance(sf, list) and len(sf) == 2:
                return _fmt(sf[0]), _fmt(sf[1], top=True)
            return _fmt(sf), _fmt(sf, top=True)
        if "pack_format" in pack:
            return _fmt(pack["pack_format"]), _fmt(pack["pack_format"], top=True)
    except (KeyError, ValueError, TypeError, IndexError):
        return None
    return None


def _show(f):
    """A format for people: 101, or 107.1."""
    return str(f[0]) if f[1] in (0, _TOP) else f"{f[0]}.{f[1]}"


def format_warning(pack, need, what):
    """Why a Java pack may not work on a server needing format `need` (major, minor), or None if
    it should. what: "data pack" or "resource pack"."""
    rng = pack_formats(pack)
    if rng is None or need is None:
        return None
    lo, hi = rng
    if lo <= need <= hi:
        return None
    made = _show(lo) if (lo[0], lo[1]) == (hi[0], 0 if hi[1] == _TOP else hi[1]) else f"{_show(lo)} to {_show(hi)}"
    older = hi < need
    return (f"Made for {'an older' if older else 'a newer'} Minecraft version ({what} format {made}; "
            f"this server needs {_show(need)}).")


def bedrock_warning(min_engine, server_version):
    """Why a Bedrock pack may not work on this server, or None: it needs a newer game version."""
    try:
        need = [int(x) for x in list(min_engine)[:3]]
        have = [int(x) for x in re.findall(r"\d+", server_version or "")[:3]]
    except (TypeError, ValueError):
        return None
    if len(need) < 3 or len(have) < 3 or need <= have:
        return None
    return (f"Made for a newer Minecraft version ({'.'.join(map(str, need))} or later; "
            f"this server is {'.'.join(map(str, have))}).")


def _bedrock_min_engine(folder):
    """min_engine_version from a Bedrock pack folder's manifest.json, or None."""
    try:
        with open(os.path.join(folder, "manifest.json"), "rb") as f:
            return _loads(f.read())["header"].get("min_engine_version")
    except (OSError, KeyError, ValueError, TypeError, AttributeError):
        return None


TURNED_OFF = " It was turned off so the server can start: turn it on to use it anyway."


def warning_note(warning, enabled, forced):
    """A pack's warning with what it means for it now (for the Packs tab), or None."""
    if not warning:
        return None
    if not enabled:
        return warning + " It's off: turn it on to use it anyway."
    if forced:
        return warning + " You turned it on anyway: if the server won't start, turn it off."
    return warning + " It will be turned off when the server next starts; to keep it on, turn it off and on again."


# --------------------------------------------------------------------------
# Finding packs in folders and archives
# --------------------------------------------------------------------------

class _DirSource:
    """A pack that is a folder on disk."""

    def __init__(self, path):
        """path: the pack folder. label is the name shown to the user; origin is where it came from.
        """
        self.path = os.path.normpath(path)
        self.label = os.path.basename(self.path)
        self.origin = self.path

    def exists(self, rel):
        """True if the pack contains this file or folder (rel uses / separators)."""
        return os.path.exists(os.path.join(self.path, rel))

    def read(self, rel):
        """The bytes of a file inside the pack."""
        with open(os.path.join(self.path, rel), "rb") as f:
            return f.read()

    def copy_dir(self, dest):
        """Copy the pack to a new folder dest."""
        shutil.copytree(self.path, dest)

    def write_zip(self, dest):
        """Pack the folder into a zip file at dest (files sorted, so the zip is always the same)."""
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
            for base, dirs, files in os.walk(self.path):
                dirs.sort()
                for f in sorted(files):
                    full = os.path.join(base, f)
                    z.write(full, os.path.relpath(full, self.path).replace(os.sep, "/"))


class _ZipSource:
    """A pack inside an archive, rooted at `root` ('' = the archive's top)."""

    def __init__(self, zpath, z, root, label):
        """zpath: the archive file. z: the open ZipFile. root: the pack's folder inside it, ending
        in "/".
        """
        self.zpath, self.z, self.root, self.label = zpath, z, root, label
        self.origin = zpath
        self.names = [n for n in z.namelist() if n.startswith(root)]

    @property
    def whole(self):
        """True if the pack is the whole archive (pack files at the top, not in a subfolder)."""
        return self.root == ""

    def exists(self, rel):
        """True if the pack contains this file or folder."""
        full = (self.root + rel).rstrip("/")
        return any(n == full or n.startswith(full + "/") for n in self.names)

    def read(self, rel):
        """The bytes of a file inside the pack."""
        return self.z.read(self.root + rel)

    def _members(self):
        """(zip entry, path inside the pack) for each file of the pack. Unsafe paths ("..") are
        skipped.
        """
        for info in self.z.infolist():
            n = info.filename
            if info.is_dir() or not n.startswith(self.root):
                continue
            rel = n[len(self.root):].replace("\\", "/")
            if not rel or rel.startswith("/") or ".." in rel.split("/"):
                continue  # unsafe path inside the archive
            yield info, rel

    def copy_dir(self, dest):
        """Unpack the pack into a new folder dest."""
        os.makedirs(dest)
        for info, rel in self._members():
            target = os.path.join(dest, *rel.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with self.z.open(info) as s, open(target, "wb") as d:
                shutil.copyfileobj(s, d)

    def write_zip(self, dest):
        """Write the pack as its own zip at dest (a plain copy if it is the whole archive)."""
        if self.whole:
            shutil.copyfile(self.zpath, dest)
            return
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as out:
            for info, rel in self._members():
                with self.z.open(info) as s, out.open(rel, "w") as d:
                    shutil.copyfileobj(s, d)


def _find_roots(names, marker):
    """The folders inside an archive that are packs: those holding `marker` directly.

    marker is "pack.mcmeta" (Java) or "manifest.json" (Bedrock). Mac's "__MACOSX" copies are
    ignored, and so is any pack found inside another pack.
    """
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
    """Extra text for an error when the file looks like a pack for the other edition."""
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
            infos = z.infolist()
            if len(infos) > FILES_MAX or sum(i.file_size for i in infos) > UNPACKED_MAX:
                errors.append(f"{name}: unpacks to more than {UNPACKED_MAX // 1024 ** 3} GB or "
                              f"{FILES_MAX} files, so it wasn't added.")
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
    """Read what we need from a Bedrock pack's manifest.json.

    Returns uuid and version (which the world files refer to), name and description (looked up in
    the pack's language file if they are keys), and kind: RESOURCE for resource packs, BEHAVIOR
    for packs with data or scripts, or None for other kinds (skins, worlds) that can't be added.
    """
    m = _loads(src.read("manifest.json"))
    h = m["header"]
    uuid = str(h["uuid"]).strip().lower()
    # The uuid becomes part of a folder name and goes into the world's pack lists, so only a real
    # uuid is accepted (anything else could, for example, point outside the packs folder).
    if not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", uuid):
        raise ValueError(f"the pack's uuid “{h['uuid']}” is not valid")
    types = {str(mod.get("type", "")).lower() for mod in m.get("modules", []) if isinstance(mod, dict)}
    if "resources" in types:
        kind = RESOURCE
    elif types & {"data", "script", "javascript"}:
        kind = BEHAVIOR
    else:
        kind = None
    return {
        "uuid": uuid,
        "version": _version_list(h.get("version", [1, 0, 0])),
        "name": _lang(src, h.get("name", "")) or src.label,
        "desc": _lang(src, h.get("description", "")),
        "kind": kind,
        "types": ", ".join(sorted(t for t in types if t)),
        "min_engine": h.get("min_engine_version"),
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
    """Read one NBT value of type t at position p in bytes b. Returns (value, next position).

    Compounds (10) become lists of [type, name, value]; lists (9) become [element type, items];
    everything else stays as its raw bytes, so writing it back gives exactly the same bytes.
    """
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
    """Append one NBT value of type t to the bytearray out (the reverse of _nbt_read)."""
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
    """The value of the entry called name with type t in a compound, or None."""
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
    except (OSError, EOFError, ValueError, IndexError, RecursionError, struct.error, gzip.BadGzipFile) as e:
        raise PackError(f"level.dat was left unchanged: {e}") from e
    data = _nbt_child(root, "Data", 10)
    dps = _nbt_child(data, "DataPacks", 10) if data is not None else None
    if dps is None:
        return []
    # level.dat names data packs in the world folder "file/<name>".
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
    # Keep the previous level.dat next to it, just in case.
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
        """path: the pack file. route: the secret-ish URL path to serve it at. log: function for
        messages.
        """
        self.path, self.route, self.port, self.log = path, route, port, log
        self.httpd = None

    def start(self):
        """Start serving in a background thread. Raises OSError if the port is taken."""
        host = self

        class Handler(BaseHTTPRequestHandler):
            """Answers each download request from a player's game."""
            server_version = "MinecraftServerManager"
            timeout = 60   # drop connections that stall, so they can't pile up

            def do_HEAD(self):
                """Some clients ask for the size first."""
                self._serve(False)

            def do_GET(self):
                """Send the pack."""
                self._serve(True)

            def _serve(self, body):
                """Send the pack file for the right path, a 404 for any other."""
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
                """Keep the default request logging out of the terminal."""
                pass

        self.httpd = ThreadingHTTPServer(("", self.port), Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def stop(self):
        """Stop serving. Done in a thread because shutdown() waits for open downloads."""
        httpd, self.httpd = self.httpd, None
        if httpd:
            def _down():
                """Shut the web server down and free its port."""
                httpd.shutdown()
                httpd.server_close()
            threading.Thread(target=_down, daemon=True).start()


# --------------------------------------------------------------------------
# Per-server pack management
# --------------------------------------------------------------------------

class PackManager:
    """Packs of one server. `ctrl` is its core.ServerController."""

    def __init__(self, ctrl):
        """ctrl: the server's core.ServerController (gives its folder, settings and world)."""
        self.ctrl = ctrl

    @property
    def cfg(self):
        """This server's settings dict. Pack choices are stored in it."""
        return self.ctrl.cfg

    @property
    def root(self):
        """The server folder."""
        return self.ctrl.directory

    # ---- packs made for another version ---------------------------------------
    # cfg["packs_forced"]: packs the user turned on although they were made for another version
    # ("data/<name>" or "bedrock/<uuid>"); they're left on.
    def forced(self, key):
        """True if the user turned this pack on anyway."""
        return key in self.cfg.get("packs_forced", [])

    def set_forced(self, key, on):
        """Remember (or forget) that the user turned this pack on anyway. Main thread only."""
        lst = [k for k in self.cfg.get("packs_forced", []) if k != key]
        if on:
            lst.append(key)
        if lst:
            self.cfg["packs_forced"] = lst
        else:
            self.cfg.pop("packs_forced", None)

    def datapack_warning(self, path):
        """Why this data pack may not work on this server's version, or None."""
        need = (server_formats(self.root) or {}).get("data")
        return format_warning(_java_mcmeta(path), need, "data pack")

    def rp_warning(self, path):
        """Why this resource pack may not work on this server's version, or None."""
        need = (server_formats(self.root) or {}).get("resource")
        return format_warning(_java_mcmeta(path), need, "resource pack")

    def bedrock_rec_warning(self, rec):
        """Why this Bedrock pack may not work on this server's version, or None."""
        me = rec.get("min_engine")
        if me is None:
            me = _bedrock_min_engine(self.bedrock_path(rec))
        return bedrock_warning(me, self.cfg.get("version"))

    def turn_off_mismatched(self):
        """Before the server starts: turn off packs made for another version that the user
        didn't turn on anyway (they can stop the server starting). Main thread only. Returns
        messages to show."""
        msgs = []
        if self.ctrl.is_java:
            for d in self.list_datapacks():
                if d["enabled"] and d["warning"] and not d["managed"] and not self.forced("data/" + d["name"]):
                    try:
                        self.set_datapack_enabled(d, False)
                    except OSError as e:
                        msgs.append(f"Data pack {d['name']}: {d['warning']} It couldn't be turned off ({e}).")
                        continue
                    msgs.append(f"Data pack {d['name']} was turned off. {d['warning']}"
                                " Turn it on in the Packs tab to use it anyway.")
        else:
            changed = False
            for rec in self.cfg.get("bedrock_packs", []):
                if rec.get("enabled", True) and os.path.isdir(self.bedrock_path(rec)) \
                        and not self.forced("bedrock/" + rec["uuid"]):
                    w = self.bedrock_rec_warning(rec)
                    if w:
                        rec["enabled"] = False
                        changed = True
                        msgs.append(f"{rec['name']} was turned off. {w} Turn it on in the Packs tab to use it anyway.")
            if changed:
                self.sync_bedrock_world()
        return msgs

    # ---- Java data packs -------------------------------------------------
    def datapack_dir(self):
        """Where the world's turned-on data packs are: <world>/datapacks."""
        return os.path.join(self.ctrl.world_dir(), "datapacks")

    def disabled_dir(self):
        """Where turned-off data packs are kept: <server>/datapacks-disabled/<world name>."""
        return os.path.join(self.root, "datapacks-disabled", os.path.basename(self.ctrl.world_dir()))

    def list_datapacks(self):
        """All data packs, on and off: dicts with name, path, enabled, desc and zip. "managed" marks
        the kit pack the app writes itself (kits.py), which the Packs tab doesn't show."""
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
                            "zip": os.path.isfile(p), "warning": self.datapack_warning(p),
                            "forced": self.forced("data/" + n), "managed": enabled and n == kits.PACK})
        return sorted(out, key=lambda x: x["name"].lower())

    def sync_level_dat(self):
        """Bring level.dat in line with the data packs that are turned on (see sync_level_dat)."""
        present = {d["name"] for d in self.list_datapacks() if d["enabled"]}
        return sync_level_dat(self.ctrl.world_dir(), present)

    def set_datapack_enabled(self, item, on, by_user=False):
        """Turn a data pack on or off by moving it between the datapacks and disabled folders.
        by_user: the user did it, so a pack made for another version that they turn on stays on
        (and one they turn off is no longer remembered as wanted)."""
        if by_user:
            self.set_forced("data/" + item["name"], bool(on and item.get("warning")))
        dest_dir = self.datapack_dir() if on else self.disabled_dir()
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, item["name"])
        if os.path.lexists(dest):
            remove_path(dest)
        shutil.move(item["path"], dest)

    def _install_datapack(self, src):
        """Copy a data pack into the server. Returns (its name, the warning if it was added
        turned off because it's made for another version, else None).

        A pack that is turned off stays off when it's replaced by a newer copy, and one made for
        another version is added turned off (unless the user turned it on anyway before). It is
        copied under a temporary ".part" name first, so a half-finished copy is never loaded by
        the server.
        """
        name = safe_name(src.label)
        whole_zip = isinstance(src, _ZipSource) and src.whole
        if whole_zip and not name.lower().endswith(".zip"):
            name += ".zip"
        was_off = os.path.lexists(os.path.join(self.disabled_dir(), name))
        warn = None
        try:
            meta = _loads(src.read("pack.mcmeta")).get("pack", {})
            warn = format_warning(meta if isinstance(meta, dict) else {},
                                  (server_formats(self.root) or {}).get("data"), "data pack")
        except (OSError, KeyError, ValueError, AttributeError, zipfile.BadZipFile):
            pass
        turned_off = bool(warn) and not was_off and not self.forced("data/" + name)
        target = self.disabled_dir() if (was_off or turned_off) else self.datapack_dir()
        os.makedirs(target, exist_ok=True)
        tmp = os.path.join(target, f".{name}.part")
        _clear(tmp)
        if whole_zip:
            shutil.copyfile(src.zpath, tmp)
        else:
            src.copy_dir(tmp)
        for d in (self.datapack_dir(), self.disabled_dir()):  # replace an older copy
            old = os.path.join(d, name)
            if os.path.lexists(old):
                remove_path(old)
        os.replace(tmp, os.path.join(target, name))
        return name, (warn if turned_off else None)

    # ---- Java resource packs ---------------------------------------------
    def rp_dir(self):
        """Where Java resource packs are kept: <server>/resourcepacks."""
        return os.path.join(self.root, "resourcepacks")

    def list_java_rps(self):
        """The resource packs: dicts with name, path, desc, size and active (the one sent to
        players).
        """
        d, active = self.rp_dir(), self.cfg.get("rp_active") or ""
        if not os.path.isdir(d):
            return []
        out = []
        for n in sorted(os.listdir(d), key=str.lower):
            p = os.path.join(d, n)
            if n.startswith(".") or not os.path.isfile(p) or not n.lower().endswith(".zip"):
                continue
            out.append({"name": n, "path": p, "desc": _java_desc(p), "size": os.path.getsize(p),
                        "active": n == active, "warning": self.rp_warning(p)})
        return out

    def _install_java_rp(self, src):
        """Save a resource pack as a zip in rp_dir. Returns (name, warning or None if too big)."""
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
        """The port the app shares the resource pack on (25580 unless changed)."""
        return int(self.cfg.get("rp_port") or DEFAULT_HOST_PORT)

    def host_address(self):
        """The address players download the pack from: the one set by the user, or this computer's.
        """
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
        """The list of Bedrock pack records added through the app (stored in the settings)."""
        return self.cfg.setdefault("bedrock_packs", [])

    def pack_dir(self, kind):
        """behavior_packs or resource_packs in the server folder."""
        return os.path.join(self.root, "behavior_packs" if kind == BEHAVIOR else "resource_packs")

    def bedrock_path(self, rec):
        """The folder of an added Bedrock pack."""
        return os.path.join(self.pack_dir(rec["kind"]), rec["folder"])

    def list_bedrock(self, kind):
        """The added Bedrock packs of one kind; missing=True if the folder has gone."""
        out = []
        for rec in self.cfg.get("bedrock_packs", []):
            if rec["kind"] == kind:
                missing = not os.path.isdir(self.bedrock_path(rec))
                out.append(dict(rec, missing=missing, warning=None if missing else self.bedrock_rec_warning(rec),
                                forced=self.forced("bedrock/" + rec["uuid"])))
        return out

    def _find_bedrock(self, uuid):
        """The pack record with this uuid, or None."""
        return next((p for p in self.cfg.get("bedrock_packs", []) if p["uuid"] == uuid), None)

    def set_bedrock_enabled(self, uuid, on):
        """Turn a Bedrock pack on or off for the world (the user did it: a pack made for another
        version that they turn on stays on)."""
        rec = self._find_bedrock(uuid)
        if rec:
            self.set_forced("bedrock/" + uuid, bool(on and self.bedrock_rec_warning(rec)))
            rec["enabled"] = on
            self.sync_bedrock_world()

    def remove_bedrock(self, uuid):
        """Remove a Bedrock pack: its record, its folder (to the Trash) and its world entry."""
        rec = self._find_bedrock(uuid)
        if not rec:
            return
        self.set_forced("bedrock/" + uuid, False)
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
            # Entries for packs the app manages are rewritten; entries for packs added some other
            # way are kept untouched after ours.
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
        """Copy Bedrock packs from the chosen files/folders (runs in a worker thread).

        A pack already added (same uuid) is replaced in its existing folder and keeps its on/off
        choice. Returns (added, problems, records); the records are saved on the main thread by
        commit_bedrock, since the settings must only be changed there.
        """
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
                _clear(tmp)
                src.copy_dir(tmp)
                if old:
                    old_path = os.path.join(self.pack_dir(old["kind"]), old["folder"])
                    if os.path.lexists(old_path):
                        remove_path(old_path)
                dest = os.path.join(pdir, folder)
                if os.path.lexists(dest):
                    remove_path(dest)
                os.replace(tmp, dest)
            warn = bedrock_warning(info["min_engine"], self.cfg.get("version"))
            off = bool(warn) and not self.forced("bedrock/" + info["uuid"]) and not (old and not old.get("enabled", True))
            rec = {"uuid": info["uuid"], "version": info["version"], "kind": kind,
                   "name": info["name"], "desc": info["desc"], "folder": folder,
                   "enabled": False if off else (old.get("enabled", True) if old else True)}
            if info["min_engine"] is not None:
                rec["min_engine"] = info["min_engine"]
            if off:
                errors.append(f"{info['name']}: {warn}{TURNED_OFF}")
            known[rec["uuid"]] = rec
            records.append(rec)
            added.append((kind, info["name"]))
        return added, errors, records

    def _import_java(self, paths, stack):
        """Copy Java packs from the chosen files/folders (runs in a worker thread).

        A pack with a data folder is installed as a data pack, one with an assets folder as a
        resource pack, and one with both as both.
        """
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
                    name, off = self._install_datapack(src)
                    added.append((DATAPACK, name))
                    if off:
                        errors.append(f"{name}: {off}{TURNED_OFF}")
                if has_assets:
                    name, warn = self._install_java_rp(src)
                    added.append((RESOURCE, name))
                    if warn:
                        errors.append(warn)
                    rp_warn = self.rp_warning(os.path.join(self.rp_dir(), name))
                    if rp_warn:
                        errors.append(f"{name}: {rp_warn} Players are told it may not work.")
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
