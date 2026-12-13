"""The app's version, from the VERSION file, and its changes, from CHANGELOG.md.

Versions are MAJOR.MINOR.PATCH (semantic versioning): PATCH goes up for fixes, MINOR for new
features, MAJOR for changes that break older set-ups. Every commit raises it (the pre-commit hook
in tools/hooks checks), with a matching entry at the top of CHANGELOG.md.
"""

import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))
VERSION_RE = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")
# a changelog heading: "## 1.2.3 - 2026-12-13"
HEADING_RE = re.compile(r"^## (\S+) - (\d{4}-\d{2}-\d{2})\s*$")


def _read_version():
    """The version in the VERSION file ("0.0.0" if it's missing or not a version)."""
    try:
        with open(os.path.join(HERE, "VERSION")) as f:
            v = f.read().strip()
    except OSError:
        return "0.0.0"
    return v if VERSION_RE.fullmatch(v) else "0.0.0"


VERSION = _read_version()


def parse(v):
    """A version as a tuple of numbers, for comparing (None if it isn't one)."""
    m = VERSION_RE.fullmatch(v or "")
    return tuple(int(x) for x in m.groups()) if m else None


def changelog(path=None):
    """The changelog's entries, newest first: [(version, date, [change, ...]), ...]."""
    try:
        with open(path or os.path.join(HERE, "CHANGELOG.md"), encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return []
    out = []
    for line in lines:
        m = HEADING_RE.match(line)
        if m:
            out.append((m.group(1), m.group(2), []))
        elif out and line.startswith("- "):
            out[-1][2].append(line[2:].strip())
        elif out and out[-1][2] and line.startswith("  ") and line.strip():
            out[-1][2][-1] += " " + line.strip()      # a change written over several lines
    return out


def changes(v=VERSION):
    """What changed in version v (a list of sentences; empty if it isn't in the changelog)."""
    return next((c for ver, _d, c in changelog() if ver == v), [])
