# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The user guide as one file, for the web browser.

The guide (docs/index.html) shows pictures from docs/img. A browser installed as a snap or a
Flatpak can't read the files inside the AppImage, so the desktop hands it only the one file it
was asked to open (through the document portal), and the pictures, the app icon at the top
included, would be missing. So the app opens a copy with the pictures inside it (as data: links),
kept in the user's cache folder and made again when the guide changes. No widgets.
"""

import base64
import mimetypes
import os
import re
import tempfile

import version

TYPES = {".svg": "image/svg+xml", ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
         ".webp": "image/webp", ".gif": "image/gif"}
# src="img/…" and href="img/…" (the pictures and the tab icon); nothing outside img/
_IMG = re.compile(r'(\s(?:src|href)=")(img/[A-Za-z0-9_.-]+)(")')


def license_url():
    """The license of this version, on GitHub."""
    src = version.source_url()       # …/tree/v1.9.1, or the repository for a development copy
    if "/tree/" in src:
        return src.replace("/tree/", "/blob/", 1) + "/LICENSE"
    return src + "/blob/main/LICENSE"


def inline(html, folder):
    """The guide's HTML with each picture from folder/img put inside it. A picture that can't be
    read keeps its link."""
    def data(m):
        """One picture as a data: link."""
        path = os.path.join(folder, m.group(2))
        kind = TYPES.get(os.path.splitext(path)[1].lower()) or mimetypes.guess_type(path)[0]
        try:
            with open(path, "rb") as f:
                raw = f.read()
        except OSError:
            return m.group(0)
        return f"{m.group(1)}data:{kind};base64,{base64.b64encode(raw).decode('ascii')}{m.group(3)}"
    html = _IMG.sub(data, html)
    return html.replace('href="../LICENSE"', f'href="{license_url()}"')


def one_file(guide, cache_dir):
    """The path of a copy of guide (docs/index.html) with its pictures inside it, in cache_dir,
    made if it's missing or older than the guide or its pictures. If it can't be made, the guide
    itself."""
    folder = os.path.dirname(guide)
    try:
        newest = max([os.path.getmtime(guide)] + [os.path.getmtime(os.path.join(folder, "img", n))
                                                  for n in os.listdir(os.path.join(folder, "img"))])
        out = os.path.join(cache_dir, f"guide-{version.VERSION}.html")
        if os.path.exists(out) and os.path.getmtime(out) >= newest:
            return out
        with open(guide, encoding="utf-8") as f:
            html = inline(f.read(), folder)
        os.makedirs(cache_dir, mode=0o700, exist_ok=True)
        for old in os.listdir(cache_dir):          # copies made by other versions
            if old.startswith("guide-") and old.endswith(".html") and old != os.path.basename(out):
                try:
                    os.remove(os.path.join(cache_dir, old))
                except OSError:
                    pass
        fd, tmp = tempfile.mkstemp(dir=cache_dir, prefix=".guide-", suffix=".html")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(html)
        os.chmod(tmp, 0o644)
        os.replace(tmp, out)
        return out
    except OSError:
        return guide
