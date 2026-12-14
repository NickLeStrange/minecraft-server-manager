# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Updating a server: finding a newer version (Java releases, Bedrock release or preview), the
update keeping to the version the user agreed to, kits and packs looked at again afterwards, and
the start that checks the updated server, with the warnings and errors it printed."""
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile

os.environ.setdefault("MCSM_USER_SERVICE", "1")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import core  # noqa: E402
from core import State  # noqa: E402

RELEASES = ("26.4", [("26.4", "u264"), ("26.3", "u263"), ("1.21.4", "u1214")])
BEDROCK = {"release": "https://x/bin-linux/bedrock-server-1.26.70.3.zip",
           "preview": "https://x/bin-linux-preview/bedrock-server-1.26.80.21.zip"}


class Versions(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.patch(core, "java_releases", lambda: RELEASES)
        self.patch(core, "fetch_json", lambda url: {"javaVersion": {"majorVersion": 25}})
        self.patch(core, "find_java", lambda req, pref=None: ("/usr/bin/java", 21))
        self.patch(core, "bedrock_links", lambda: dict(BEDROCK))

    def patch(self, mod, name, value):
        old = getattr(mod, name)
        setattr(mod, name, value)
        self.addCleanup(setattr, mod, name, old)

    def server(self, kind, version, **kw):
        cfg = dict(core.new_server_cfg("s1", "Test", kind, self.dir), version=version, **kw)
        return core.ServerController(cfg, lambda: None)

    def test_java(self):
        c = self.server("java", "1.21.4")
        info = c.check_update()
        self.assertEqual((info["current"], info["latest"], info["newer"]), ("1.21.4", "26.4", True))
        self.assertEqual((info["java_required"], info["java_found"]), (25, 21), "the Java the new one needs")
        self.assertFalse(self.server("java", "26.4").check_update()["newer"])

    def test_java_folder_added_as_it_was(self):
        with zipfile.ZipFile(os.path.join(self.dir, "server.jar"), "w") as z:
            z.writestr("version.json", json.dumps({"id": "26.3"}))
        c = self.server("java", "existing")
        self.assertEqual(c.installed_version(), "26.3", "read from server.jar")
        self.assertTrue(c.check_update()["newer"])

    def test_bedrock_channels(self):
        info = self.server("bedrock", "1.26.60.1").check_update()
        self.assertEqual((info["channel"], info["latest"], info["newer"]), ("release", "1.26.70.3", True))
        info = self.server("bedrock", "1.26.80.2").check_update()
        self.assertEqual((info["channel"], info["latest"]), ("preview", "1.26.80.21"),
                         "newer than the release: a preview server stays on previews")
        info = self.server("bedrock", "1.26.70.3", channel="preview").check_update()
        self.assertEqual(info["channel"], "preview")
        self.assertFalse(self.server("bedrock", "1.26.70.3").check_update()["newer"])
        self.assertGreater(core.version_key("1.26.70.10"), core.version_key("1.26.70.9"), "numbers, not text")

    def test_only_the_agreed_version(self):
        c = self.server("java", "1.21.4")
        installed = []
        self.patch(core, "install_java", lambda cfg, v, url, progress, eula: installed.append((v, url, eula)))
        with self.assertRaises(RuntimeError, msg="a newer one came out since the check"):
            c.update_software(None, expect="26.3")
        self.assertEqual(installed, [])
        self.assertEqual(c.update_software(None, expect="26.4"), "Updated to Java Edition 26.4.")
        self.assertEqual(installed, [("26.4", "u264", False)], "the EULA isn't accepted again")
        self.assertIn("Already", self.server("java", "26.4").update_software(None))


class FakeServer:
    """Just enough of a ServerController for the update actions."""

    def __init__(self, kind="java"):
        self.cfg = {"id": "s1", "name": "Test", "type": kind, "version": "1.21.4",
                    "kits": [{"name": "starter"}], "packs_forced": ["data/old pack"]}
        self.is_java = kind == "java"
        self.state, self.proc, self.players = State.STOPPED, None, []
        self.log_lines, self.kits_written, self.version = [], 0, "1.21.4"
        self.started_ok = True

        class Packs:
            def list_datapacks(_self):
                return [{"name": "old pack", "enabled": True, "managed": False, "warning": "Made for 1.20."},
                        {"name": "fine pack", "enabled": True, "managed": False, "warning": None},
                        {"name": "kits", "enabled": True, "managed": True, "warning": None}]
        self.packs = Packs()

    def installed_version(self):
        return self.version

    def run_busy(self, label, fn, on_done):
        on_done(True, fn(None))
        return True

    def update_software(self, progress, expect=None):
        self.version = expect
        return f"Updated to Java Edition {expect}."

    def write_kits(self):
        self.kits_written += 1

    def _save_cfg(self):
        pass

    def required_java(self):
        return 25

    def start(self):
        if not self.started_ok:
            self.log_lines.append(("[Manager] Cannot start: Java 25 or newer is not installed.", "sys"))
            return False
        self.state, self.proc = State.STARTING, object()
        return True


class Ctx:
    def __init__(self, session):
        self.session, self.answer = session, None

    def done(self, v):
        self.answer = ("ok", v)

    def fail(self, e):
        self.answer = ("fail", str(e))


class Actions(unittest.TestCase):
    def setUp(self):
        import actions
        self.A = actions
        host = actions.Host.__new__(actions.Host)
        host._checks = {}
        host._sync_soon = lambda: None
        host.scheduler = type("Sch", (), {"play_closed": lambda self, c: False})()
        host.kits = type("Kits", (), {"ready": lambda self, c: True})()
        self.host, self.c = host, FakeServer()
        self.ctx = Ctx(actions.owner_session())

    def run_action(self, name, params):
        return self.A.ACTIONS[name].fn(self.host, self.c, params, self.ctx)

    def test_permissions(self):
        self.assertEqual(self.A.ACTIONS["server.update_check"].perm, "update")
        self.assertEqual(self.A.ACTIONS["server.update"].perm, "update")
        self.assertEqual(self.A.ACTIONS["server.check_start"].perm, "power")

    def test_update_then_kits_and_packs(self):
        self.run_action("server.update", {"version": "26.4"})
        kind, ans = self.ctx.answer
        self.assertEqual(kind, "ok")
        self.assertTrue(ans["updated"])
        self.assertEqual(ans["version"], "26.4")
        self.assertEqual(ans["packs_off"], [["old pack", "Made for 1.20."]], "only packs made for another version")
        self.assertEqual(self.c.kits_written, 1, "kits written for the new version")
        self.assertNotIn("packs_forced", self.c.cfg, "packs turned on anyway are checked again")

    def test_update_refused_while_running(self):
        self.c.state = State.RUNNING
        with self.assertRaises(self.A.ActionError):
            self.run_action("server.update", {})

    def test_check_start_reports_warnings(self):
        self.run_action("server.check_start", {})
        self.assertIsNone(self.ctx.answer, "waits for the server")
        watch = self.host._check_watch
        watch(self.c, "log", ("[12:00:00] [Server thread/INFO]: Loading", None))
        watch(self.c, "log", ("[12:00:01] [Server thread/WARN]: Pack old pack failed", "warn"))
        watch(self.c, "log", ("[12:00:02] [Server thread/ERROR]: Couldn't load", "error"))
        self.c.state = State.RUNNING
        watch(self.c, "state", None)
        kind, ans = self.ctx.answer
        self.assertTrue(ans["ok"])
        self.assertEqual([tag for _t, tag in ans["lines"]], ["warn", "error"], "only warnings and errors")
        self.assertEqual(self.host._checks, {})

    def test_check_start_server_stops(self):
        self.run_action("server.check_start", {})
        self.c.state, self.c.proc = State.STOPPED, None
        self.host._check_watch(self.c, "state", None)
        self.assertFalse(self.ctx.answer[1]["ok"])
        self.assertIn("stopped while starting", self.ctx.answer[1]["reason"])

    def test_check_start_cannot_start(self):
        self.c.started_ok = False
        self.run_action("server.check_start", {})
        self.assertFalse(self.ctx.answer[1]["ok"])
        self.assertIn("Java 25", self.ctx.answer[1]["reason"], "the reason from the console")

    def test_check_start_outside_play_time(self):
        self.host.scheduler = type("Sch", (), {"play_closed": lambda self, c: True})()
        self.ctx = Ctx(self.A.Session("kid", {"power", "view"}))
        self.c.cfg["schedule"] = {}
        with self.assertRaises(self.A.ActionError):
            self.run_action("server.check_start", {})


if __name__ == "__main__":
    unittest.main()
