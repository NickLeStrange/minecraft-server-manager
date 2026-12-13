# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Starting the background service from the AppImage: if running the AppImage again fails (no
FUSE, or a sandbox such as the AppImage catalogue's test), the app tries once more with
--appimage-extract-and-run, so the window doesn't end at an error."""
import os
import sys
import tempfile
import unittest
from unittest import mock

os.environ.setdefault("MCSM_USER_SERVICE", "1")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import client  # noqa: E402


class FakeProc:
    def __init__(self, code):
        self.code = code

    def poll(self):
        return self.code


class StartService(unittest.TestCase):
    def setUp(self):
        fd, self.appimage = tempfile.mkstemp(prefix="mcsm-fake-", suffix=".AppImage")
        os.close(fd)
        self.addCleanup(os.unlink, self.appimage)
        self.c = client.ServiceClient.__new__(client.ServiceClient)
        self.c.system = False

    def run_connect(self, first_exit, fallback_works=True):
        started = []

        def popen(cmd, **_kw):
            started.append(cmd)
            if len(started) == 1:
                return FakeProc(first_exit)
            return FakeProc(None if fallback_works else 1)

        def try_():
            return "socket" if len(started) == 2 and fallback_works else None

        with mock.patch.dict(os.environ, {"APPIMAGE": self.appimage}), \
                mock.patch.object(client.subprocess, "Popen", side_effect=popen), \
                mock.patch.object(self.c, "_try", side_effect=try_), \
                mock.patch.object(client.time, "sleep"), \
                mock.patch.object(client.time, "monotonic", side_effect=iter(range(0, 10000))):
            try:
                return self.c._connect(), started
            except client.ServiceError:
                return None, started

    def test_appimage_failing_falls_back_to_extract_and_run(self):
        sock, started = self.run_connect(first_exit=127)
        self.assertEqual(sock, "socket")
        self.assertEqual(started, [[self.appimage, "--service"],
                                   [self.appimage, "--appimage-extract-and-run", "--service"]])

    def test_no_fallback_while_the_first_start_is_running(self):
        sock, started = self.run_connect(first_exit=None)
        self.assertIsNone(sock)
        self.assertEqual(len(started), 1, "a slow start isn't started twice")

    def test_falls_back_only_once(self):
        sock, started = self.run_connect(first_exit=1, fallback_works=False)
        self.assertIsNone(sock)
        self.assertEqual(len(started), 2)


if __name__ == "__main__":
    unittest.main()
