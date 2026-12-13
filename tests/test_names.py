# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The app's name is Overworldly. The marks it leaves on the system (the Caddy settings file and
the firewall rules) use its ID instead of its name, and the marks older versions left under
earlier names are still recognised, so those set-ups keep working. Earlier names appear nowhere
else, apart from the changelog's history."""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("MCSM_USER_SERVICE", "1")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import system  # noqa: E402

NAME = "Overworldly"
EARLIER = ("Worldkeeper", "Minecraft Server Manager")


class SystemMarks(unittest.TestCase):
    def caddyfile(self, text):
        d = tempfile.mkdtemp(prefix="mcsm-names-")
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        path = os.path.join(d, "Caddyfile")
        with open(path, "w") as f:
            f.write(text)
        return mock.patch.object(system, "CADDYFILE", path)

    def test_marks_carry_no_name(self):
        for mark in (system.CADDY_MARK, system.FIREWALL_COMMENT):
            for name in (NAME,) + EARLIER:
                self.assertNotIn(name, mark)

    def test_caddyfile_current_and_earlier_marks(self):
        marks = (system.CADDY_MARK,) + tuple(f"# Written by {n}." for n in EARLIER)
        for mark in marks:
            with self.subTest(mark=mark), self.caddyfile(mark + " The web portal.\n"):
                self.assertTrue(system.caddyfile_is_ours_or_missing())
        with self.caddyfile("# Someone else's Caddyfile\n"):
            self.assertFalse(system.caddyfile_is_ours_or_missing())

    def firewall_calls(self, allow):
        calls = []
        with mock.patch.object(system.shutil, "which", return_value="/usr/sbin/ufw"), \
                mock.patch.object(system.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 0, "Status: active\n", "")), \
                mock.patch.object(system, "run", side_effect=lambda cmd, **k: calls.append(cmd)):
            system.firewall(8443, allow=allow)
        return calls

    def test_firewall_removes_earlier_rules_too(self):
        deleted = {c[-1] for c in self.firewall_calls(False) if c[:2] == ["ufw", "delete"]}
        self.assertEqual(deleted, {system.FIREWALL_COMMENT} | {f"{n} portal" for n in EARLIER})
        calls = self.firewall_calls(True)
        added = {c[-1] for c in calls if c[:2] == ["ufw", "allow"]}
        deleted = {c[-1] for c in calls if c[:2] == ["ufw", "delete"]}
        self.assertEqual(added, {system.FIREWALL_COMMENT})
        self.assertEqual(deleted, {f"{n} portal" for n in EARLIER})
        for net in system.PRIVATE_NETS:   # for each network, the earlier rules go before the new one
            mine = [c for c in calls if net in c]
            self.assertEqual(mine[-1][:2], ["ufw", "allow"])


class Name(unittest.TestCase):
    def test_earlier_names_only_in_history_and_marks(self):
        allowed = {"CHANGELOG.md", "system.py", "tests/test_names.py"}
        args = ["git", "grep", "-l", "-i", "-e", "minecraft-server-manager", "-e", "Minecraft_Server_Manager"]
        for name in EARLIER:
            args += ["-e", name]
        out = subprocess.run(args, cwd=ROOT, capture_output=True, text=True)
        if out.returncode not in (0, 1):
            self.skipTest("not a git checkout")
        self.assertEqual(set(out.stdout.split()) - allowed, set())

    def test_name_used(self):
        import version
        self.assertTrue(version.SOURCE_URL.endswith("/overworldly"))
        with open(os.path.join(ROOT, "app.py")) as f:
            self.assertIn(f'APP_NAME = "{NAME}"', f.read())
        with open(os.path.join(ROOT, "packaging", "build-appimage.sh")) as f:
            self.assertIn(f"{NAME}-x86_64.AppImage", f.read())


if __name__ == "__main__":
    unittest.main()
