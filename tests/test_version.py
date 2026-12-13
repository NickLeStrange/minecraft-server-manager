# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The version: well formed, matching the changelog, used by the app, and raised by every commit
that changes the app or the portal."""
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

    def put(self, path, text="x\n"):
        os.makedirs(os.path.join(self.d, os.path.dirname(path)), exist_ok=True)
        self.write_file(path, text)

    def test_repo_files_need_no_version(self):
        """The README, policies, .github, tests and tools aren't part of the app."""
        for path in ("README.md", "CODE_OF_CONDUCT.md", "SECURITY.md", ".github/workflows/x.yml",
                     "tests/test_x.py", "tools/build-wiki.py", "tools/hooks/pre-commit"):
            with self.subTest(path=path):
                self.put(path, path + "\n")
                r = self.commit("repo: " + path)
                self.assertEqual(r.returncode, 0, r.stderr)

    def test_app_files_need_a_version(self):
        """The code, the portal, the guide, the packaging and the license are."""
        for path in ("core.py", "portal/app.js", "docs/index.html", "packaging/AppRun",
                     "install.sh", "LICENSE", "CHANGELOG.md"):
            with self.subTest(path=path):
                self.put(path, path + "\n")
                r = self.commit("app: " + path)
                self.assertNotEqual(r.returncode, 0, path)
                self.assertIn("changes the app: " + path, r.stderr)
                self.git("reset", "-q", "--hard")

    def test_mixed_needs_a_version(self):
        self.put("README.md")
        self.put("portal/app.css")
        self.assertNotEqual(self.commit("both").returncode, 0)

    def test_repo_only_commit_may_still_raise_it(self):
        self.put("README.md")
        self.write_file("VERSION", "1.0.1\n")
        r = self.commit("bump without changelog")
        self.assertNotEqual(r.returncode, 0, "a raised version still needs its changelog entry")
        self.write("1.0.1", "1.0.1", "1.0.0")
        self.assertEqual(self.commit("bump").returncode, 0)

    def test_amend_repo_only(self):
        self.write_file("app.py", "print(2)\n")
        self.write("1.0.1", "1.0.1", "1.0.0")
        self.assertEqual(self.commit("fix").returncode, 0)
        self.put("README.md")
        self.assertEqual(self.commit("fix", "--amend").returncode, 0)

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
