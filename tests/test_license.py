# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The license (GNU AGPL v3 or later): in the repository, in every source file, shipped with the
app, and shown in the app, the portal and the guide. (The portal's /license page itself is
checked against a real portal in test_security.py, PortalFiles.test_license.)"""
import hashlib
import os
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import version  # noqa: E402

SPDX = "SPDX-License-Identifier: AGPL-3.0-or-later"
# the license text as published by the FSF (https://www.gnu.org/licenses/agpl-3.0.txt)
AGPL_SHA256 = "0d96a4ff68ad6d4b6f1f30f713b18d5184912ba8dd389f86aa7710db079abcb0"


def read(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return f.read()


def tracked():
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True)
    return out.stdout.split() if out.returncode == 0 else []


class LicenseFile(unittest.TestCase):
    def test_is_agpl3(self):
        text = read("LICENSE")
        self.assertTrue(text.lstrip().startswith("GNU AFFERO GENERAL PUBLIC LICENSE"))
        self.assertIn("Version 3, 19 November 2007", text)
        self.assertEqual(hashlib.sha256(text.encode()).hexdigest(), AGPL_SHA256,
                         "the license text is unchanged")

    def test_version_module(self):
        self.assertEqual(version.LICENSE_SPDX, "AGPL-3.0-or-later")
        self.assertEqual(version.license_text(), read("LICENSE"))
        self.assertTrue(version.source_url().startswith(version.SOURCE_URL))
        self.assertTrue(version.source_url("1.2.3").endswith("/tree/v1.2.3"))
        self.assertEqual(version.source_url("nonsense"), version.SOURCE_URL)


class Headers(unittest.TestCase):
    def test_every_source_file(self):
        files = tracked()
        if not files:
            self.skipTest("not a git checkout")
        code = [f for f in files if f.endswith((".py", ".js", ".css", ".html", ".sh"))
                or f in ("packaging/AppRun", "tools/hooks/pre-commit")]
        self.assertGreater(len(code), 20)
        for f in code:
            with self.subTest(file=f):
                self.assertIn(SPDX, "".join(read(f).splitlines(True)[:4]), "near the top")


class Shipped(unittest.TestCase):
    def test_appimage(self):
        self.assertRegex(read("packaging/build-appimage.sh"), r'cp [^\n]*"\$ROOT/LICENSE"')

    def test_system_install(self):
        self.assertIn('"LICENSE")', read("system.py"))


class Shown(unittest.TestCase):
    def test_about_dialog(self):
        app = read("app.py")
        self.assertIn("license_type=Gtk.License.AGPL_3_0", app)
        self.assertIn("version.license_text()", app)
        self.assertIn("version.source_url()", app)

    def test_portal_page(self):
        page = read("portal/index.html")
        self.assertIn('href="/license"', page)
        self.assertIn('href="/source"', page, "filled in with this version's source by the portal")

    def test_guide(self):
        self.assertIn('href="../LICENSE"', read("docs/index.html"))

    def test_readme(self):
        self.assertIn("[GNU Affero General Public License, version 3 or later](LICENSE)", read("README.md"))


if __name__ == "__main__":
    unittest.main()
