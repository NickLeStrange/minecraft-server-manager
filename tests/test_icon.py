# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The app's icon is the same everywhere it's shown, and the tray can draw it."""
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
APP_ID = "io.github.McServerManager"
MASTER = os.path.join(ROOT, "packaging", APP_ID + ".svg")


def read(path, mode="r"):
    with open(os.path.join(ROOT, path), mode) as f:
        return f.read()


class Icon(unittest.TestCase):
    def test_copies_match(self):
        """The portal and the guide carry their own copy (they're served from their own
        folders): it must be the same picture as the app icon."""
        master = read(MASTER, "rb")
        for copy in ("portal/icon.svg", "docs/img/icon.svg"):
            with self.subTest(copy=copy):
                self.assertEqual(read(copy, "rb"), master,
                                 f"{copy} differs from packaging/{APP_ID}.svg: copy it again")

    def test_used(self):
        """The shortcut, install script, portal and guide all point at the icon."""
        checks = {
            "packaging/" + APP_ID + ".desktop": "Icon=" + APP_ID,
            "install.sh": "Icon=" + APP_ID,
            "portal/index.html": 'src="/static/icon.svg"',
            "docs/index.html": 'src="img/icon.svg"',
            "README.md": "packaging/" + APP_ID + ".svg",
        }
        for path, text in checks.items():
            with self.subTest(path=path):
                self.assertIn(text, read(path))
        self.assertNotIn("applications-games", read("app.py"))

    def test_tray_pixmaps(self):
        """The tray's pictures are ARGB: the top-left corner is see-through (rounded), the
        middle is opaque green."""
        import tray
        maps = tray.icon_pixmaps(MASTER, sizes=(32,))
        self.assertEqual(len(maps), 1)
        w, h, data = maps[0]
        self.assertEqual((w, h, len(data)), (32, 32, 32 * 32 * 4))
        self.assertEqual(data[0], 0)                       # corner: alpha 0
        a, r, g, b = data[(16 * 32 + 1) * 4:(16 * 32 + 1) * 4 + 4]
        self.assertEqual(a, 255)
        self.assertGreater(g, r)
        self.assertGreater(g, b)


if __name__ == "__main__":
    unittest.main()
