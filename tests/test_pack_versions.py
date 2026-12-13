# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Packs made for another Minecraft version: found, added turned off, turned off before a start,
and left on when the user turns them on anyway. Run: python3 -m unittest discover tests"""

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("MCSM_USER_SERVICE", "1")

import core    # noqa: E402
import packs   # noqa: E402

# removed packs are deleted outright here, never put in the desktop's Trash
packs.remove_path = packs._clear


def server_jar(path, pack_version):
    """A stand-in server.jar holding only version.json."""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("version.json", json.dumps({"id": "test", "pack_version": pack_version}))


def data_pack(path, name, **meta):
    """A data pack zip whose pack.mcmeta "pack" part is meta."""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("pack.mcmeta", json.dumps({"pack": dict(description=name, **meta)}))
        z.writestr(f"data/{name}/function/hi.mcfunction", "say hi\n")
    return path


def bedrock_pack(folder, name, uuid, min_engine):
    """A Bedrock behavior pack folder."""
    os.makedirs(folder)
    with open(os.path.join(folder, "manifest.json"), "w") as f:
        json.dump({"format_version": 2, "header": {"name": name, "uuid": uuid, "version": [1, 0, 0],
                                                   "min_engine_version": min_engine},
                   "modules": [{"type": "data", "uuid": "11111111-2222-3333-4444-555555555555",
                                "version": [1, 0, 0]}]}, f)
    return folder


class Formats(unittest.TestCase):
    """Reading formats from server.jar and pack.mcmeta."""

    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_server_formats(self):
        jar = os.path.join(self.d, "server.jar")
        for pv, want in (({"resource_major": 104, "resource_minor": 0, "data_major": 129, "data_minor": 2},
                          {"data": (129, 2), "resource": (104, 0)}),
                         ({"resource": 34, "data": 48}, {"data": (48, 0), "resource": (34, 0)}),
                         (7, {"data": (7, 0), "resource": (7, 0)})):
            server_jar(jar, pv)
            st = os.stat(jar)
            os.utime(jar, (st.st_atime, st.st_mtime + 1))      # a new jar, as after an update
            self.assertEqual(packs.server_formats(self.d), want)
        os.remove(jar)
        self.assertIsNone(packs.server_formats(self.d))

    def test_pack_formats(self):
        T = packs._TOP
        self.assertEqual(packs.pack_formats({"pack_format": 48}), ((48, 0), (48, T)))
        self.assertEqual(packs.pack_formats({"pack_format": 48, "supported_formats": [41, 48]}), ((41, 0), (48, T)))
        self.assertEqual(packs.pack_formats({"supported_formats": {"min_inclusive": 41, "max_inclusive": 48}}),
                         ((41, 0), (48, T)))
        self.assertEqual(packs.pack_formats({"min_format": 101, "max_format": [107, 1]}), ((101, 0), (107, 1)))
        self.assertEqual(packs.pack_formats({"min_format": [88, 0], "max_format": 94}), ((88, 0), (94, T)))
        self.assertIsNone(packs.pack_formats({"description": "no format"}))
        self.assertIsNone(packs.pack_formats({"pack_format": "nonsense"}))

    def test_warning(self):
        old = {"min_format": 101, "max_format": [107, 1]}
        w = packs.format_warning(old, (129, 0), "data pack")
        self.assertIn("older", w)
        self.assertIn("101 to 107.1", w)
        self.assertIn("129", w)
        self.assertIsNone(packs.format_warning(old, (105, 3), "data pack"))
        self.assertIn("newer", packs.format_warning({"pack_format": 130}, (129, 0), "data pack"))
        self.assertIn("format 48;", packs.format_warning({"pack_format": 48}, (129, 0), "data pack"))
        self.assertIsNone(packs.format_warning({}, (129, 0), "data pack"))
        self.assertIsNone(packs.format_warning(old, None, "data pack"))

    def test_bedrock_warning(self):
        self.assertIsNone(packs.bedrock_warning([1, 20, 0], "1.21.50.07"))
        self.assertIsNone(packs.bedrock_warning([1, 21, 50], "1.21.50.07"))
        self.assertIn("newer", packs.bedrock_warning([1, 21, 60], "1.21.50.07"))
        self.assertIsNone(packs.bedrock_warning([1, 22, 0], "existing"))
        self.assertIsNone(packs.bedrock_warning(None, "1.21.50"))

    def test_note(self):
        self.assertIsNone(packs.warning_note(None, True, False))
        self.assertIn("It's off", packs.warning_note("W.", False, False))
        self.assertIn("anyway", packs.warning_note("W.", True, True))
        self.assertIn("next starts", packs.warning_note("W.", True, False))


class JavaServer(unittest.TestCase):
    """A Java server needing data pack format 129."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.srv = os.path.join(self.d, "srv")
        os.makedirs(os.path.join(self.srv, "world"))
        server_jar(os.path.join(self.srv, "server.jar"), {"resource_major": 104, "resource_minor": 0,
                                                           "data_major": 129, "data_minor": 0})
        self.cfg = core.new_server_cfg("t1", "Test", "java", self.srv)
        self.c = core.ServerController(self.cfg, lambda: None)
        self.pm = self.c.packs
        self.src = os.path.join(self.d, "in")
        os.makedirs(self.src)

    def tearDown(self):
        shutil.rmtree(self.d)

    def by_name(self):
        return {d["name"]: d for d in self.pm.list_datapacks()}

    def test_import(self):
        old = data_pack(os.path.join(self.src, "old.zip"), "old", min_format=101, max_format=[107, 1])
        new = data_pack(os.path.join(self.src, "new.zip"), "new", min_format=120, max_format=130)
        added, problems, _ = self.pm.import_paths([old, new])
        self.assertEqual(sorted(n for _, n in added), ["new.zip", "old.zip"])
        dp = self.by_name()
        self.assertFalse(dp["old.zip"]["enabled"], "a pack for another version is added turned off")
        self.assertIn("older", dp["old.zip"]["warning"])
        self.assertTrue(dp["new.zip"]["enabled"])
        self.assertIsNone(dp["new.zip"]["warning"])
        self.assertTrue(any("old.zip" in p and "turn it on" in p for p in problems))
        self.assertFalse(any("new.zip" in p for p in problems))

    def test_forced(self):
        old = data_pack(os.path.join(self.src, "old.zip"), "old", pack_format=48)
        self.pm.import_paths([old])
        item = self.by_name()["old.zip"]
        self.pm.set_datapack_enabled(item, True, by_user=True)       # "turn it on anyway"
        self.assertEqual(self.cfg["packs_forced"], ["data/old.zip"])
        item = self.by_name()["old.zip"]
        self.assertTrue(item["enabled"] and item["forced"])
        self.assertEqual(self.pm.turn_off_mismatched(), [], "a pack turned on anyway stays on at start")
        self.assertTrue(self.by_name()["old.zip"]["enabled"])
        _, problems, _ = self.pm.import_paths([old])                    # a new copy keeps the choice
        self.assertTrue(self.by_name()["old.zip"]["enabled"])
        self.assertFalse(problems)
        self.pm.set_datapack_enabled(self.by_name()["old.zip"], False, by_user=True)
        self.assertNotIn("packs_forced", self.cfg, "turning it off forgets the choice")

    def test_turned_off_at_start(self):
        # a pack already on from before (like packs added before this check existed)
        dpdir = os.path.join(self.srv, "world", "datapacks")
        os.makedirs(dpdir)
        data_pack(os.path.join(dpdir, "silence mobs (MC 26.2).zip"), "s", min_format=101, max_format=[107, 1])
        data_pack(os.path.join(dpdir, "fine.zip"), "f", min_format=129, max_format=129)
        msgs = self.pm.turn_off_mismatched()
        self.assertEqual(len(msgs), 1)
        self.assertIn("silence mobs", msgs[0])
        dp = self.by_name()
        self.assertFalse(dp["silence mobs (MC 26.2).zip"]["enabled"])
        self.assertTrue(dp["fine.zip"]["enabled"])
        self.assertTrue(os.path.isfile(os.path.join(self.pm.disabled_dir(), "silence mobs (MC 26.2).zip")))

    def test_no_check_without_formats(self):
        os.remove(os.path.join(self.srv, "server.jar"))
        old = data_pack(os.path.join(self.src, "old.zip"), "old", pack_format=48)
        self.pm.import_paths([old])
        self.assertTrue(self.by_name()["old.zip"]["enabled"], "can't tell: added turned on as before")

    def test_resource_pack_warning(self):
        buf = os.path.join(self.src, "rp.zip")
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("pack.mcmeta", json.dumps({"pack": {"description": "rp", "pack_format": 34}}))
            z.writestr("assets/minecraft/x.txt", "x")
        _, problems, _ = self.pm.import_paths([buf])
        rp = self.pm.list_java_rps()[0]
        self.assertIn("resource pack format 34", rp["warning"])
        self.assertFalse(rp["active"], "never chosen by itself")
        self.assertTrue(any("may not work" in p for p in problems))


class BedrockServer(unittest.TestCase):
    """A Bedrock server, version 1.21.50."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.srv = os.path.join(self.d, "srv")
        os.makedirs(os.path.join(self.srv, "worlds", "Bedrock level"))
        self.cfg = core.new_server_cfg("b1", "Bed", "bedrock", self.srv)
        self.cfg["version"] = "1.21.50.07"
        self.c = core.ServerController(self.cfg, lambda: None)
        self.pm = self.c.packs
        self.src = os.path.join(self.d, "in")

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_import_and_force(self):
        newer = bedrock_pack(os.path.join(self.src, "newer"), "Newer", "aaaaaaaa-0000-0000-0000-000000000001", [1, 22, 0])
        fine = bedrock_pack(os.path.join(self.src, "fine"), "Fine", "aaaaaaaa-0000-0000-0000-000000000002", [1, 20, 0])
        added, problems, records = self.pm.import_paths([newer, fine])
        self.pm.commit_bedrock(records)
        recs = {r["name"]: r for r in self.pm.list_bedrock(packs.BEHAVIOR)}
        self.assertFalse(recs["Newer"]["enabled"])
        self.assertIn("newer", recs["Newer"]["warning"])
        self.assertTrue(recs["Fine"]["enabled"])
        self.assertIsNone(recs["Fine"]["warning"])
        self.assertTrue(any("Newer" in p for p in problems))
        with open(os.path.join(self.srv, "worlds", "Bedrock level", "world_behavior_packs.json")) as f:
            world = json.load(f)
        self.assertEqual([e["pack_id"] for e in world], ["aaaaaaaa-0000-0000-0000-000000000002"])
        self.pm.set_bedrock_enabled("aaaaaaaa-0000-0000-0000-000000000001", True)
        self.assertEqual(self.cfg["packs_forced"], ["bedrock/aaaaaaaa-0000-0000-0000-000000000001"])
        self.assertEqual(self.pm.turn_off_mismatched(), [])
        self.pm.remove_bedrock("aaaaaaaa-0000-0000-0000-000000000001")
        self.assertNotIn("packs_forced", self.cfg)

    def test_turned_off_at_start(self):
        uid = "aaaaaaaa-0000-0000-0000-000000000003"
        folder = bedrock_pack(os.path.join(self.srv, "behavior_packs", "old_aaaaaaaa"), "Old", uid, [1, 22, 0])
        self.cfg["bedrock_packs"] = [{"uuid": uid, "version": [1, 0, 0], "kind": packs.BEHAVIOR, "name": "Old",
                                      "desc": "", "folder": os.path.basename(folder), "enabled": True}]
        msgs = self.pm.turn_off_mismatched()
        self.assertEqual(len(msgs), 1)
        self.assertFalse(self.cfg["bedrock_packs"][0]["enabled"])


class RemoveMany(unittest.TestCase):
    """packs.remove_many, through the action layer (the desktop owner's session), with the app's
    settings file in a temporary folder."""

    def setUp(self):
        import actions
        self.actions = actions
        self.d = tempfile.mkdtemp()
        self.saved = (core.CONFIG_DIR, core.CONFIG_FILE)
        core.CONFIG_DIR = os.path.join(self.d, "config")
        core.CONFIG_FILE = os.path.join(core.CONFIG_DIR, "servers.json")
        self.srv = os.path.join(self.d, "srv")
        dp = os.path.join(self.srv, "world", "datapacks")
        os.makedirs(dp)
        os.makedirs(os.path.join(self.srv, "resourcepacks"))
        server_jar(os.path.join(self.srv, "server.jar"), {"resource_major": 104, "resource_minor": 0,
                                                           "data_major": 129, "data_minor": 0})
        for n in ("a.zip", "b.zip", "keep.zip"):
            data_pack(os.path.join(dp, n), n[:-4], pack_format=48)
        for n in ("r1.zip", "r2.zip"):
            with zipfile.ZipFile(os.path.join(self.srv, "resourcepacks", n), "w") as z:
                z.writestr("pack.mcmeta", json.dumps({"pack": {"description": n, "pack_format": 34}}))
        cfg = core.new_server_cfg("t1", "Test", "java", self.srv)
        cfg["rp_active"] = "r1.zip"
        cfg["packs_forced"] = ["data/a.zip"]
        os.makedirs(core.CONFIG_DIR)
        with open(core.CONFIG_FILE, "w") as f:
            json.dump({"servers": [cfg], "templates": []}, f)
        self.host = actions.Host(lambda ev: None)
        self.owner = actions.owner_session()

    def tearDown(self):
        core.CONFIG_DIR, core.CONFIG_FILE = self.saved
        shutil.rmtree(self.d)

    def call(self, name, params):
        out = {}
        self.host.call(self.owner, name, dict(params, server="t1"), lambda ok, v: out.update(ok=ok, v=v), None)
        return out

    def test_data_packs(self):
        r = self.call("packs.remove_many", {"kind": "datapack", "names": ["a.zip", "b.zip", "gone.zip"]})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["v"]["removed"], ["a.zip", "b.zip"])
        self.assertEqual(len(r["v"]["problems"]), 1)
        self.assertEqual(r["v"]["applies"], "start", "the server is stopped: applies when it starts")
        left = [d["name"] for d in self.host.ctrls["t1"].packs.list_datapacks()]
        self.assertEqual(left, ["keep.zip"])
        self.assertNotIn("packs_forced", self.host.ctrls["t1"].cfg, "a removed pack's choice is forgotten")

    def test_resource_packs(self):
        r = self.call("packs.remove_many", {"kind": "rp", "names": ["r1.zip"]})
        self.assertTrue(r["ok"], r)
        self.assertEqual(self.host.ctrls["t1"].cfg["rp_active"], "", "the removed pack is no longer sent")
        self.assertEqual([x["name"] for x in self.host.ctrls["t1"].packs.list_java_rps()], ["r2.zip"])

    def test_refused(self):
        for bad in ({"kind": "datapack", "names": []}, {"kind": "datapack", "names": "a.zip"},
                    {"kind": "world", "names": ["a.zip"]}, {"kind": "datapack", "names": [1]}):
            self.assertFalse(self.call("packs.remove_many", bad)["ok"], bad)
        viewer = self.actions.Session("viewer", {"view"})
        out = {}
        self.host.call(viewer, "packs.remove_many", {"server": "t1", "kind": "datapack", "names": ["a.zip"]},
                       lambda ok, v: out.update(ok=ok, v=v), None)
        self.assertFalse(out["ok"])
        self.assertIn("permission", out["v"])


if __name__ == "__main__":
    unittest.main()
