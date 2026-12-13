# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The AppImage's packaging meets the AppImage catalogue's rules (appimage.github.io): AppStream
metainfo that validates, no stray metainfo or excluded libraries, update information, and a
check of every release the way the catalogue tests it."""
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import version  # noqa: E402

spec = importlib.util.spec_from_file_location("metainfo", os.path.join(ROOT, "packaging", "metainfo.py"))
metainfo = importlib.util.module_from_spec(spec)
spec.loader.exec_module(metainfo)


def read(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return f.read()


class Metainfo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.xml = metainfo.build()
        cls.root = ET.fromstring(cls.xml)

    def test_identity(self):
        r = self.root
        self.assertEqual(r.get("type"), "desktop-application")
        self.assertEqual(r.findtext("id"), "io.github.McServerManager")
        self.assertEqual(r.findtext("name"), "Worldkeeper")
        self.assertEqual(r.findtext("project_license"), "AGPL-3.0-or-later")
        self.assertEqual(r.find("launchable").text, "io.github.McServerManager.desktop")
        self.assertTrue(os.path.isfile(os.path.join(ROOT, "packaging", r.find("launchable").text)))

    def test_only_link_types_older_appstream_knows(self):
        """The catalogue validates with Ubuntu 22.04's appstreamcli, where a newer link type
        is a warning, and a warning fails."""
        types = {u.get("type") for u in self.root.findall("url")}
        self.assertTrue(types)
        self.assertLessEqual(types, metainfo.URL_TYPES)

    def test_releases_from_changelog(self):
        releases = self.root.findall("releases/release")
        self.assertEqual(releases[0].get("version"), version.VERSION, "the newest release is this version")
        log = version.changelog()
        self.assertEqual([(x.get("version"), x.get("date")) for x in releases],
                         [(v, d) for v, d, _c in log[:metainfo.RELEASES]])
        for x in releases:
            self.assertTrue(x.findall("description/ul/li"), "each release says what changed")

    def test_screenshots_exist_at_this_version(self):
        shots = self.root.findall("screenshots/screenshot")
        self.assertEqual(sum(1 for s in shots if s.get("type") == "default"), 1)
        for s in shots:
            url = s.findtext("image")
            with self.subTest(url=url):
                self.assertIn(f"/v{version.VERSION}/docs/img/", url)
                self.assertTrue(os.path.isfile(os.path.join(ROOT, "docs", "img", url.rsplit("/", 1)[1])))

    def test_code_and_bold_in_changelog(self):
        self.assertEqual(metainfo.inline("Use `a<b>` **now** & then"),
                         "Use <code>a&lt;b&gt;</code> now &amp; then")

    def test_appstreamcli_validates(self):
        if not shutil.which("appstreamcli"):
            self.skipTest("appstreamcli isn't installed")
        d = tempfile.mkdtemp(prefix="mcsm-metainfo-")
        self.addCleanup(shutil.rmtree, d, True)
        os.makedirs(os.path.join(d, "usr/share/metainfo"))
        os.makedirs(os.path.join(d, "usr/share/applications"))
        with open(os.path.join(d, "usr/share/metainfo/io.github.McServerManager.appdata.xml"), "w") as f:
            f.write(self.xml)
        shutil.copy(os.path.join(ROOT, "packaging/io.github.McServerManager.desktop"),
                    os.path.join(d, "usr/share/applications"))
        r = subprocess.run(["appstreamcli", "validate-tree", "--no-net", os.path.join(d, "usr")],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


class Build(unittest.TestCase):
    def setUp(self):
        self.script = read("packaging/build-appimage.sh")

    def test_catalogue_rules(self):
        s = self.script
        self.assertIn('rm -rf "$U/share/metainfo"', s, "conda's stray metainfo is removed")
        self.assertIn("libgcc_s.so.1", s, "libgcc_s (on the excludelist) is removed")
        self.assertIn('metainfo.py" "$U/share/metainfo/$APP_ID.appdata.xml"', s,
                      "named .appdata.xml: the catalogue's lint only looks for that")

    def test_update_information(self):
        m = re.search(r'UPDATE_INFO="([^"]+)"', self.script)
        kind, owner, repo, tag, zsync = m.group(1).split("|")
        self.assertEqual((kind, tag), ("gh-releases-zsync", "latest"))
        self.assertEqual(f"https://github.com/{owner}/{repo}", version.SOURCE_URL)
        self.assertEqual(zsync, "Worldkeeper-x86_64.AppImage.zsync")
        self.assertIn('-u "$UPDATE_INFO"', self.script)

    def test_release_uploads_zsync_and_checks(self):
        wf = read(".github/workflows/release.yml")
        self.assertIn('"dist/$APPIMAGE.zsync"', wf)
        self.assertIn("uses: ./.github/workflows/catalog-check.yml", wf)
        check = read(".github/workflows/catalog-check.yml")
        self.assertIn("runs-on: ubuntu-22.04", check)
        self.assertIn("--net=none", check)
        for url in re.findall(r"https://raw\.githubusercontent\.com/\S+", check):
            with self.subTest(url=url):
                self.assertRegex(url, r"/[0-9a-f]{40}/", "pinned to a commit")
        for uses in re.findall(r"uses: (\S+)", read(".github/workflows/release.yml") + check):
            if uses.startswith("./"):
                continue
            with self.subTest(action=uses):
                self.assertRegex(uses, r"^actions/[\w-]+@[0-9a-f]{40}$", "GitHub's own, pinned to a commit")


if __name__ == "__main__":
    unittest.main()
