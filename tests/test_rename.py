# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The app was renamed from Minecraft Server Manager to Worldkeeper (1.3.0). Set-ups made before
that must keep working: the app still recognises the Caddy settings file and the firewall rules
it made under the old name. And the old name is gone from everything else."""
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

OLD = "Minecraft Server Manager"


class OlderSetUps(unittest.TestCase):
    def caddyfile(self, text):
        d = tempfile.mkdtemp(prefix="mcsm-rename-")
        self.addCleanup(lambda: __import__("shutil").rmtree(d, ignore_errors=True))
        path = os.path.join(d, "Caddyfile")
        with open(path, "w") as f:
            f.write(text)
        return mock.patch.object(system, "CADDYFILE", path)

    def test_caddyfile_old_and_new_mark(self):
        for mark in (system.CADDY_MARK, "# Written by Minecraft Server Manager."):
            with self.subTest(mark=mark), self.caddyfile(mark + " The web portal.\n"):
                self.assertTrue(system.caddyfile_is_ours_or_missing())
        with self.caddyfile("# Someone else's Caddyfile\n"):
            self.assertFalse(system.caddyfile_is_ours_or_missing())

    def test_firewall_removes_old_rules_too(self):
        calls = []
        with mock.patch.object(system.shutil, "which", return_value="/usr/sbin/ufw"), \
                mock.patch.object(system.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 0, "Status: active\n", "")), \
                mock.patch.object(system, "run", side_effect=lambda cmd, **k: calls.append(cmd)):
            system.firewall(8443, allow=False)
        deleted = {c[-1] for c in calls if c[:2] == ["ufw", "delete"]}
        self.assertEqual(deleted, {"Worldkeeper portal", OLD + " portal"})
        calls.clear()
        with mock.patch.object(system.shutil, "which", return_value="/usr/sbin/ufw"), \
                mock.patch.object(system.subprocess, "run",
                                  return_value=subprocess.CompletedProcess([], 0, "Status: active\n", "")), \
                mock.patch.object(system, "run", side_effect=lambda cmd, **k: calls.append(cmd)):
            system.firewall(8443, allow=True)
        self.assertTrue(calls and all(c[-1] == "Worldkeeper portal" and "delete" not in c for c in calls))


class NewName(unittest.TestCase):
    def test_old_name_only_where_it_belongs(self):
        """The old name stays only in the changelog's history, the README's "formerly", the
        desktop entries' generic name (so menus still find it), the portal's authenticator hint,
        and the markers above."""
        allowed = {"CHANGELOG.md", "README.md", "install.sh", "packaging/io.github.McServerManager.desktop",
                   "portal/app.js", "system.py", "tests/test_rename.py"}
        out = subprocess.run(["git", "grep", "-l", "-e", OLD, "-e", "minecraft-server-manager",
                              "-e", "Minecraft_Server_Manager"], cwd=ROOT, capture_output=True, text=True)
        if out.returncode not in (0, 1):
            self.skipTest("not a git checkout")
        self.assertEqual(set(out.stdout.split()) - allowed, set())

    def test_new_name_used(self):
        import version
        self.assertTrue(version.SOURCE_URL.endswith("/worldkeeper"))
        with open(os.path.join(ROOT, "app.py")) as f:
            self.assertIn('APP_NAME = "Worldkeeper"', f.read())
        with open(os.path.join(ROOT, "packaging", "build-appimage.sh")) as f:
            self.assertIn("Worldkeeper-x86_64.AppImage", f.read())


if __name__ == "__main__":
    unittest.main()
