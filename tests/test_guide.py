# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The guide the app opens is one file with its pictures inside it, so a browser that's only
handed that one file (a snap or Flatpak browser, through the document portal) shows them all."""
import os
import re
import shutil
import sys
import tempfile
import time
import unittest

os.environ.setdefault("MCSM_USER_SERVICE", "1")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import guide  # noqa: E402

GUIDE = os.path.join(ROOT, "docs", "index.html")


class OneFile(unittest.TestCase):
    def setUp(self):
        self.cache = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.cache)

    def test_nothing_outside_the_file(self):
        path = guide.one_file(GUIDE, self.cache)
        self.assertTrue(path.startswith(self.cache))
        with open(path, encoding="utf-8") as f:
            html = f.read()
        local = [m for m in re.findall(r'(?:src|href)="([^"#]+)"', html)
                 if not m.startswith(("https://", "http://", "mailto:", "data:"))]
        self.assertEqual(local, [], "every picture and link works without the docs folder")
        self.assertIn('class="logo" src="data:image/svg+xml;base64,', html, "the icon at the top")
        self.assertIn("/LICENSE", html)

    def test_made_again_only_when_needed(self):
        path = guide.one_file(GUIDE, self.cache)
        made = os.path.getmtime(path)
        time.sleep(0.01)
        self.assertEqual(guide.one_file(GUIDE, self.cache), path)
        self.assertEqual(os.path.getmtime(path), made, "kept while the guide hasn't changed")
        open(os.path.join(self.cache, "guide-0.1.0.html"), "w").close()
        os.utime(path, (1000, 1000))         # older than the guide
        guide.one_file(GUIDE, self.cache)
        self.assertGreater(os.path.getmtime(path), 1000, "made again for a newer guide")
        self.assertEqual([n for n in os.listdir(self.cache) if n.endswith(".html")], [os.path.basename(path)],
                         "copies of other versions are removed")

    def test_falls_back_to_the_guide(self):
        self.assertEqual(guide.one_file(GUIDE, "/proc/no-such-folder"), GUIDE)

    def test_license_link(self):
        self.assertRegex(guide.license_url(), r"^https://github\.com/NickLeStrange/overworldly/blob/(v[\d.]+|main)/LICENSE$")


if __name__ == "__main__":
    unittest.main()
