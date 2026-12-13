# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The version: well formed, matching the changelog, used by the app, and raised on every commit."""
import datetime
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import version  # noqa: E402

HOOK = os.path.join(ROOT, "tools", "hooks", "pre-commit")


def read(path):
    with open(os.path.join(ROOT, path)) as f:
        return f.read()


class Version(unittest.TestCase):
    def test_version_file(self):
        text = read("VERSION").strip()
        self.assertRegex(text, version.VERSION_RE.pattern + r"\Z")
        self.assertEqual(version.VERSION, text)

    def test_changelog(self):
        entries = version.changelog()
        self.assertTrue(entries, "CHANGELOG.md has entries")
        self.assertEqual(entries[0][0], version.VERSION, "the newest changelog entry is this version")
        previous_v, previous_d = None, None
        for v, d, changes in entries:
            with self.subTest(version=v):
                self.assertIsNotNone(version.parse(v), "a MAJOR.MINOR.PATCH version")
                datetime.date.fromisoformat(d)
                self.assertTrue(changes, "says what changed")
                if previous_v:
                    self.assertLess(version.parse(v), version.parse(previous_v), "newest first, no repeats")
                    self.assertLessEqual(d, previous_d)
            previous_v, previous_d = v, d
        self.assertEqual(len(re.findall(r"^## ", read("CHANGELOG.md"), re.M)), len(entries),
                         "every heading is '## X.Y.Z - YYYY-MM-DD'")

    def test_used_everywhere(self):
        self.assertIn("APP_VERSION = version.VERSION", read("app.py"))
        self.assertIn('"version": version.VERSION', read("service.py"))
        self.assertIn('"version": version.VERSION', read("actions.py"))
        self.assertIn("S.version", read("portal/app.js"))
        self.assertIn('"$ROOT/VERSION" "$ROOT/CHANGELOG.md"', read("packaging/build-appimage.sh"))
        self.assertIn('("VERSION", "CHANGELOG.md", "LICENSE")', read("system.py"))
        self.assertTrue(version.changes(), "What's New has this version's changes")

    def test_security_policy_supports_this_version(self):
        """SECURITY.md's supported-versions table names this version's MAJOR.MINOR as the newest,
        and every older line as unsupported."""
        major, minor, _ = version.parse(version.VERSION)
        rows = re.findall(r"^\| (\d+)\.(\d+)\.x( \(newest\))? \| (Yes|No)\b", read("SECURITY.md"), re.M)
        self.assertTrue(rows, "SECURITY.md has a supported-versions table")
        newest = [(int(a), int(b)) for a, b, n, ok in rows if n and ok == "Yes"]
        self.assertEqual(newest, [(major, minor)],
                         f"SECURITY.md must list {major}.{minor}.x (newest) as supported")
        for a, b, n, ok in rows:
            if not n:
                self.assertEqual(ok, "No")
                self.assertLess((int(a), int(b)), (major, minor))


class Hook(unittest.TestCase):
    """The pre-commit hook, run by git in a throwaway repository."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="mcsm-hook-")
        self.git("init", "-q", "-b", "main")
        self.write("1.0.0", "1.0.0")
        self.write_file("app.py", "print(1)\n")
        self.git("add", "-A")
        self.assertEqual(self.commit("first").returncode, 0)

    def tearDown(self):
        shutil.rmtree(self.d, ignore_errors=True)

    def git(self, *args):
        return subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                               "-c", f"core.hooksPath={os.path.dirname(HOOK)}", *args],
                              cwd=self.d, capture_output=True, text=True)

    def write_file(self, name, text):
        with open(os.path.join(self.d, name), "w") as f:
            f.write(text)

    def write(self, ver, *changelog_versions):
        self.write_file("VERSION", ver + "\n")
        self.write_file("CHANGELOG.md", "# Changelog\n\n" + "".join(
            f"## {v} - 2026-12-13\n\n- Something.\n\n" for v in changelog_versions))

    def commit(self, msg, *extra):
        self.git("add", "-A")
        return self.git("commit", "-q", "-m", msg, *extra)

    def test_raised(self):
        self.write_file("app.py", "print(2)\n")
        self.write("1.0.1", "1.0.1", "1.0.0")
        self.assertEqual(self.commit("fix").returncode, 0)

    def test_forgotten(self):
        self.write_file("app.py", "print(2)\n")
        r = self.commit("fix")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("wasn't raised", r.stderr)

    def test_lowered(self):
        self.write("0.9.0", "0.9.0", "1.0.0")
        self.assertNotEqual(self.commit("oops").returncode, 0)

    def test_needs_changelog_entry(self):
        self.write_file("VERSION", "1.1.0\n")
        r = self.commit("feature")
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("CHANGELOG.md needs an entry for 1.1.0", r.stderr)

    def test_not_a_version(self):
        self.write_file("VERSION", "1.1\n")
        self.assertNotEqual(self.commit("bad").returncode, 0)

    def test_amend(self):
        self.write_file("app.py", "print(2)\n")
        self.write("1.0.1", "1.0.1", "1.0.0")
        self.assertEqual(self.commit("fix").returncode, 0)
        self.write_file("app.py", "print(3)\n")
        self.assertEqual(self.commit("fix", "--amend").returncode, 0, "the amended commit keeps its version")

    def test_merge(self):
        self.git("checkout", "-q", "-b", "side")
        self.write_file("side.txt", "x")
        self.write("1.0.1", "1.0.1", "1.0.0")
        self.assertEqual(self.commit("side").returncode, 0)
        self.git("checkout", "-q", "main")
        self.write_file("main.txt", "y")
        self.write("1.1.0", "1.1.0", "1.0.0")
        self.assertEqual(self.commit("main").returncode, 0)
        r = self.git("merge", "-q", "--no-edit", "-X", "ours", "side")
        self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
