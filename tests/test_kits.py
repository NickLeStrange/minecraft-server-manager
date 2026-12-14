# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Kits (kits.py): checking them, writing their items for each Minecraft version, the data pack,
and answering players who type !kit.

The item lines below are the ones real servers (1.18.2, 1.20.4, 1.20.6, 1.21.4, 1.21.5 and 26.4)
accepted, with every kind of extra, when kits were made: if one changes, try it on a real server
of that version before changing the test."""
import json
import os
import shutil
import sys
import tempfile
import unittest

os.environ.setdefault("MCSM_USER_SERVICE", "1")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import kits as K  # noqa: E402

SWORD = {"item": "diamond_sword", "count": 1, "name": 'Bob\'s "Blade" \\ ü',
         "enchants": [["sharpness", 5], ["unbreaking", 3]], "potion": "", "unbreakable": True}
BOOK = {"item": "enchanted_book", "count": 2, "name": "", "enchants": [["mending", 1]], "potion": "",
        "unbreakable": False}
ARROW = {"item": "tipped_arrow", "count": 70, "name": "", "enchants": [], "potion": "long_poison",
         "unbreakable": False}
LISTS = {"item": ["bread", "diamond_sword", "enchanted_book", "potion", "tipped_arrow"],
         "enchantment": ["sharpness", "unbreaking", "mending"], "potion": ["swiftness", "long_poison"]}


def kit(**kw):
    """A checked kit with these changes."""
    k = {"id": "k1", "name": "starter", "items": [{"item": "bread", "count": 16}]}
    k.update(kw)
    return K.clean_kit(k)


class Items(unittest.TestCase):
    def test_nbt_before_1_20_5(self):
        self.assertEqual(K.item_stack(SWORD, 9),
                         'minecraft:diamond_sword{Enchantments:[{id:"minecraft:sharpness",lvl:5s},'
                         '{id:"minecraft:unbreaking",lvl:3s}],display:{Name:\'"Bob\\\'s \\\\"Blade\\\\" \\\\\\\\ ü"\'},'
                         'Unbreakable:1b}')
        self.assertEqual(K.item_stack(BOOK, 26), 'minecraft:enchanted_book{StoredEnchantments:[{id:"minecraft:mending",lvl:1s}]}')
        self.assertEqual(K.item_stack(ARROW, 26), 'minecraft:tipped_arrow{Potion:"minecraft:long_poison"}')

    def test_components_1_20_5_to_1_21_4(self):
        self.assertEqual(K.item_stack(SWORD, 41),
                         'minecraft:diamond_sword[enchantments={levels:{"minecraft:sharpness":5,"minecraft:unbreaking":3}},'
                         'custom_name=\'"Bob\\\'s \\\\"Blade\\\\" \\\\\\\\ ü"\',unbreakable={}]')
        self.assertEqual(K.item_stack(BOOK, 61), 'minecraft:enchanted_book[stored_enchantments={levels:{"minecraft:mending":1}}]')

    def test_components_from_1_21_5(self):
        self.assertEqual(K.item_stack(SWORD, 71),
                         'minecraft:diamond_sword[enchantments={"minecraft:sharpness":5,"minecraft:unbreaking":3},'
                         'custom_name="Bob\'s \\"Blade\\" \\\\ ü",unbreakable={}]')
        self.assertEqual(K.item_stack(BOOK, 101), 'minecraft:enchanted_book[stored_enchantments={"minecraft:mending":1}]')
        self.assertEqual(K.item_stack(ARROW, 71), 'minecraft:tipped_arrow[potion_contents={potion:"minecraft:long_poison"}]')
        self.assertEqual(K.item_stack({"item": "bread", "count": 1}, 71), "minecraft:bread")

    def test_big_counts_in_stacks(self):
        self.assertEqual([l.rsplit(" ", 1)[1] for l in K.give_lines(ARROW, 71)], ["64", "6"])
        self.assertTrue(all(l.startswith("give @s ") for l in K.give_lines(ARROW, 71)))

    def test_one_command_per_line(self):
        """A name can't add a line (and so another command) to the function."""
        it = K.clean_item({"item": "bread", "count": 1, "name": "a\nsay hi\r§4red"})
        self.assertEqual(it["name"], "asay hi4red")
        for fmt in (9, 41, 71):
            self.assertEqual(len(K.function_text({"name": "x", "items": [it]}, fmt).splitlines()), 2)


class Checking(unittest.TestCase):
    def test_good_kit(self):
        k = kit(name=" Starter ", players=["Alex", "alex", "Sam"], allow="players", limit="every", every=2, unit="days")
        self.assertEqual((k["name"], k["players"], k["limit"], k["every"], k["unit"]),
                         ("starter", ["Alex", "Sam"], "every", 2, "days"))
        self.assertEqual(k["items"][0], {"item": "bread", "count": 16, "name": "", "enchants": [], "potion": "",
                                         "unbreakable": False})

    def test_refused(self):
        bad = [dict(name="two words"), dict(name="list"), dict(name=""), dict(players=["not a name!"]),
               dict(limit="sometimes"), dict(unit="weeks"), dict(allow="ops"), dict(id="../x"),
               dict(items=[{"item": "bread", "count": 0}]), dict(items=[{"item": "bread", "count": K.MAX_COUNT + 1}]),
               dict(items=[{"item": "Bread Loaf"}]), dict(items=[{"item": "air"}]),
               dict(items=[{"item": "bread", "enchants": [["sharpness", 0]]}]),
               dict(items=[{"item": "bread", "enchants": [["sharpness", 256]]}]),
               dict(items=[{"item": "bread", "potion": "swiftness"}]),
               dict(items=[{"item": "bread"}] * (K.MAX_ITEMS + 1))]
        for change in bad:
            with self.subTest(change=str(change)[:60]):
                with self.assertRaises(K.KitError):
                    kit(**change)

    def test_server_lists(self):
        """With the server's own lists, only what its version has is accepted."""
        self.assertEqual(K.clean_item(dict(SWORD), LISTS)["enchants"], [["sharpness", 5], ["unbreaking", 3]])
        self.assertEqual(K.clean_item({"item": "minecraft:BREAD"}, LISTS)["item"], "bread")
        for it in ({"item": "netherite_sword"}, {"item": "bread", "enchants": [["fortune", 1]]},
                   {"item": "potion", "potion": "luck"}):
            with self.subTest(it=it), self.assertRaises(K.KitError):
                K.clean_item(it, LISTS)

    def test_names_differ(self):
        with self.assertRaises(K.KitError):
            K.clean_kits([{"name": "a"}, {"name": "A"}])
        out = K.clean_kits([{"id": "x", "name": "a"}, {"id": "x", "name": "b"}])
        self.assertNotEqual(out[0]["id"], out[1]["id"])


class Pack(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mcsm-kits-")
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_files_per_version(self):
        k = [kit(id="a1"), kit(id="b2", name="off", enabled=False), kit(id="c3", name="empty", items=[])]
        old = K.pack_files(k, (26, 0))
        self.assertEqual(sorted(old), ["data/mcsm_kits/functions/kit/a1.mcfunction", "pack.mcmeta"])
        self.assertEqual(json.loads(old["pack.mcmeta"])["pack"]["pack_format"], 26)
        new = K.pack_files(k, (101, 2))
        self.assertIn("data/mcsm_kits/function/kit/a1.mcfunction", new)
        meta = json.loads(new["pack.mcmeta"])["pack"]
        self.assertEqual((meta["min_format"], meta["max_format"], "pack_format" in meta), ([101, 2], [101, 2], False))
        self.assertEqual(K.pack_files([kit(enabled=False)], (101, 0)), {})

    def test_write_and_remove(self):
        self.assertTrue(K.write_pack(self.dir, [kit()], (71, 0)))
        self.assertTrue(os.path.isfile(os.path.join(self.dir, K.PACK, "pack.mcmeta")))
        self.assertFalse(K.write_pack(self.dir, [kit()], (71, 0)), "unchanged: no reload needed")
        self.assertTrue(K.write_pack(self.dir, [kit(items=[{"item": "apple"}])], (71, 0)))
        self.assertEqual(sorted(os.listdir(self.dir)), [K.PACK], "no half-written copy left behind")
        self.assertTrue(K.write_pack(self.dir, [], (71, 0)))
        self.assertFalse(os.path.exists(os.path.join(self.dir, K.PACK)))
        self.assertFalse(K.write_pack(self.dir, [], (71, 0)))

    def test_1_13_has_no_format(self):
        K.write_pack(self.dir, [kit()], None)
        with open(os.path.join(self.dir, K.PACK, "pack.mcmeta")) as f:
            self.assertEqual(json.load(f)["pack"]["pack_format"], K.FMT_OLDEST)


class Lines(unittest.TestCase):
    P = "[18:02:11] [Server thread/INFO]: "

    def test_requests(self):
        self.assertEqual(K.match_request(self.P + "<Alex> !kit Starter"), ("Alex", "Starter"))
        self.assertEqual(K.match_request(self.P + "[Not Secure] <Sam_2> !kits"), ("Sam_2", None))
        self.assertEqual(K.match_request(self.P + "<Alex> !KIT   daily  "), ("Alex", "daily"))

    def test_nobody_can_ask_for_someone_else(self):
        for text in ("<Bob> <Alex> !kit starter", "System chat: <Alex> !kit starter", "[Alex] !kit starter",
                     "* Alex !kit starter", "<Bob> hello !kit starter", "<Alex> !kit starter please",
                     "Alex: !kit starter"):
            with self.subTest(text=text):
                self.assertIsNone(K.match_request(self.P + text))
        self.assertIsNone(K.match_request("<Alex> !kit starter"))

    def test_failures_only_from_the_server(self):
        self.assertTrue(K.RE_FAILED.match("[19:09:53] [Server thread/ERROR]: Failed to load function mcsm_kits:kit/abc1"))
        self.assertIsNone(K.RE_FAILED.match(self.P + "<Bob> Failed to load function mcsm_kits:kit/abc1"))
        self.assertTrue(K.RE_RELOADING.match(self.P + "System chat: Reloading!"))
        self.assertIsNone(K.RE_RELOADING.match(self.P + "<Bob> Reloading!"))


class FakeServer:
    """Just enough of a ServerController for kits.Kits."""

    def __init__(self, kits, players=("Alex",)):
        self.cfg = {"id": "s1", "kits": K.clean_kits(kits)}
        self.players = list(players)
        self.sent, self.lines = [], []

    def send(self, command, echo=True):
        self.sent.append(command)
        return True

    def log(self, text, tag=None):
        self.lines.append(text)


class Requests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.saved = 0
        self.k = K.Kits(self.save, clock=lambda: self.now)

    def save(self):
        self.saved += 1

    def ask(self, srv, arg, player="Alex"):
        self.now += K.THROTTLE + 1
        srv.sent.clear()
        self.k.request(srv, player, arg)
        return srv.sent

    def told(self, sent):
        return "".join(json.loads(c.split(" ", 2)[2])["extra"][1]["text"] for c in sent if c.startswith("tellraw"))

    def test_claim(self):
        srv = FakeServer([{"id": "a1", "name": "starter", "items": [{"item": "bread", "count": 3}]}])
        sent = self.ask(srv, "STARTER")
        self.assertEqual(sent[0], "execute as Alex run function mcsm_kits:kit/a1")
        self.assertTrue(sent[1].startswith("tellraw Alex "), "told privately, not in everyone's chat")
        self.assertEqual(srv.cfg["kit_claims"], {"a1": {"alex": self.now}})
        self.assertTrue(any("3 × Bread" in l for l in srv.lines), "the details are in the console")
        self.assertEqual(self.saved, 1)

    def test_limits(self):
        srv = FakeServer([{"id": "o1", "name": "once", "limit": "once", "items": [{"item": "bread"}]},
                          {"id": "d1", "name": "daily", "limit": "every", "every": 1, "unit": "days",
                           "items": [{"item": "bread"}]}])
        self.ask(srv, "once")
        self.assertIn("already had", self.told(self.ask(srv, "once")))
        self.ask(srv, "daily")
        sent = self.ask(srv, "daily")
        self.assertNotIn("execute", " ".join(sent))
        self.assertIn("again in 23 h", self.told(sent))
        self.now += 86400
        self.assertTrue(self.ask(srv, "daily")[0].startswith("execute as Alex"))

    def test_allow_list(self):
        srv = FakeServer([{"id": "v1", "name": "vip", "allow": "players", "players": ["sam"],
                           "items": [{"item": "bread"}]}], players=("Alex", "Sam"))
        self.assertIn("no kit called", self.told(self.ask(srv, "vip")))
        self.assertTrue(self.ask(srv, "vip", "Sam")[0].startswith("execute as Sam"))

    def test_list_and_unknown(self):
        srv = FakeServer([{"id": "a1", "name": "starter", "items": [{"item": "bread"}]},
                          {"id": "b1", "name": "secret", "allow": "players", "players": ["Sam"], "items": [{"item": "bread"}]},
                          {"id": "c1", "name": "off", "enabled": False, "items": [{"item": "bread"}]}])
        sent = self.ask(srv, None)
        self.assertEqual(len(sent), 1, "one private message")
        names = [p["text"] for p in json.loads(sent[0].split(" ", 2)[2])["extra"][2:] if p.get("color") == "green"]
        self.assertEqual(names, ["starter"], "only kits that are on and for this player")
        self.assertIn("no kit called", self.told(self.ask(srv, "off")))
        self.assertIn("no kit called", self.told(self.ask(srv, "nothing")))

    def test_flooding_ignored(self):
        srv = FakeServer([{"id": "a1", "name": "starter", "items": [{"item": "bread"}]}])
        self.k.request(srv, "Alex", "nothing")
        self.k.request(srv, "Alex", "nothing")
        self.k.request(srv, "alex", None)
        self.assertEqual(len(srv.sent), 1, "asking again within a moment is ignored")

    def test_not_online(self):
        srv = FakeServer([{"id": "a1", "name": "starter", "items": [{"item": "bread"}]}], players=())
        self.assertEqual(self.ask(srv, "starter"), [])

    def test_broken_kit(self):
        """A kit the server couldn't load is refused, and doesn't count as claimed."""
        srv = FakeServer([{"id": "a1", "name": "starter", "items": [{"item": "bread"}]}])
        self.assertTrue(self.k.on_line(srv, "[19:09:53] [Server thread/ERROR]: Failed to load function mcsm_kits:kit/a1"))
        sent = self.ask(srv, "starter")
        self.assertNotIn("execute", " ".join(sent))
        self.assertIn("can't be given", self.told(sent))
        self.assertNotIn("a1", srv.cfg.get("kit_claims", {}))
        self.assertFalse(self.k.give(srv, "Alex", srv.cfg["kits"][0]))
        self.k.loading(srv)
        self.assertTrue(self.ask(srv, "starter")[0].startswith("execute"))

    def test_gift_is_not_a_claim(self):
        srv = FakeServer([{"id": "a1", "name": "starter", "limit": "once", "items": [{"item": "bread"}]}])
        self.assertTrue(self.k.give(srv, "Alex", srv.cfg["kits"][0]))
        self.assertEqual(srv.cfg.get("kit_claims", {}), {})


class DataPackList(unittest.TestCase):
    """The kit pack is a data pack in the world, but the Packs tab neither shows nor changes it."""

    def test_managed(self):
        import packs
        d = tempfile.mkdtemp(prefix="mcsm-kitpack-")
        self.addCleanup(shutil.rmtree, d, True)

        class Ctrl:
            cfg = {"id": "s1", "type": "java"}
            directory = d
            is_java = True

            def world_dir(self):
                return os.path.join(d, "world")
        pm = packs.PackManager(Ctrl())
        K.write_pack(pm.datapack_dir(), [kit()], (71, 0))
        os.makedirs(os.path.join(pm.datapack_dir(), "other"))
        with open(os.path.join(pm.datapack_dir(), "other", "pack.mcmeta"), "w") as f:
            f.write('{"pack": {"pack_format": 71, "description": "x"}}')
        found = {x["name"]: x["managed"] for x in pm.list_datapacks()}
        self.assertEqual(found, {K.PACK: True, "other": False})


class Actions(unittest.TestCase):
    """The service's kit actions, on a stand-in server."""

    def setUp(self):
        import actions
        from core import State
        self.A, self.State = actions, State
        d = tempfile.mkdtemp(prefix="mcsm-kitact-")
        self.addCleanup(shutil.rmtree, d, True)
        host = actions.Host.__new__(actions.Host)    # without starting timers or servers
        host.saves = 0
        host.save = lambda: setattr(host, "saves", host.saves + 1)
        host.kits = K.Kits(host.save)
        host._kits_reload = set()
        host._kit_lists = lambda c: LISTS
        self.host = host
        test = self

        class Ctrl:
            cfg = {"id": "s1", "type": "java"}
            directory = d
            is_java = True
            state = State.RUNNING
            players = ["Alex"]
            sent, infos = [], []

            def write_kits(self):
                return K.write_pack(os.path.join(d, "world", "datapacks"), self.cfg.get("kits") or [], (71, 0))

            def send(self, cmd, echo=True):
                self.sent.append(cmd)
                return True

            def info(self, text):
                self.infos.append(text)

            def log(self, text, tag=None):
                self.infos.append(text)

            def is_active(self):
                return self.state in test.State.ACTIVE
        self.c = Ctrl()

    def run_action(self, name, params):
        return self.A.ACTIONS[name].fn(self.host, self.c, params, None)

    def test_set_writes_the_pack_and_reloads(self):
        kits = [{"name": "starter", "items": [dict(SWORD)]}]
        self.assertEqual(self.run_action("kits.set", {"kits": kits}), "reloaded")
        self.assertEqual(self.c.sent, ["reload"])
        self.assertEqual(self.run_action("kits.set", {"kits": self.c.cfg["kits"]}), "none", "nothing changed")
        self.c.state = self.State.STOPPED
        self.assertEqual(self.run_action("kits.set", {"kits": []}), "start")
        self.assertFalse(os.path.exists(os.path.join(self.c.directory, "world", "datapacks", K.PACK)))

    def test_set_refuses_bad_kits(self):
        for kits in ([{"name": "x", "items": [{"item": "netherite_sword"}]}], [{"name": "a b"}], "nope"):
            with self.subTest(kits=kits), self.assertRaises(self.A.ActionError):
                self.run_action("kits.set", {"kits": kits})
        self.c.is_java = False
        with self.assertRaises(self.A.ActionError):
            self.run_action("kits.set", {"kits": []})

    def test_removed_kits_forget_their_claims(self):
        self.run_action("kits.set", {"kits": [{"id": "a1", "name": "a"}, {"id": "b1", "name": "b"}]})
        self.c.cfg["kit_claims"] = {"a1": {"alex": 1}, "b1": {"alex": 1}}
        self.run_action("kits.set", {"kits": [k for k in self.c.cfg["kits"] if k["id"] == "a1"]})
        self.assertEqual(self.c.cfg["kit_claims"], {"a1": {"alex": 1}})
        self.run_action("kits.reset", {"id": "a1", "player": "Alex"})
        self.assertEqual(self.c.cfg["kit_claims"], {"a1": {}})

    def test_give(self):
        self.run_action("kits.set", {"kits": [{"id": "a1", "name": "a", "items": [{"item": "bread"}]},
                                              {"id": "b1", "name": "off", "enabled": False, "items": [{"item": "bread"}]}]})
        self.c.sent.clear()
        self.assertTrue(self.run_action("kits.give", {"id": "a1", "player": "Alex"}))
        self.assertEqual(self.c.sent[0], "execute as Alex run function mcsm_kits:kit/a1")
        for params in ({"id": "a1", "player": "Sam"}, {"id": "b1", "player": "Alex"}, {"id": "zz", "player": "Alex"}):
            with self.subTest(params=params), self.assertRaises(self.A.ActionError):
                self.run_action("kits.give", params)

    def test_permission(self):
        self.assertIn("kits", self.A.PERMS)
        for name in ("kits.set", "kits.reset", "kits.give"):
            self.assertEqual(self.A.ACTIONS[name].perm, "kits")


if __name__ == "__main__":
    unittest.main()
