# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The wiki builder (tools/build-wiki.py) turns the whole user guide into wiki pages whose
links, pictures and page-to-page navigation all work."""
import importlib.util
import os
import re
import shutil
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("build_wiki", os.path.join(ROOT, "tools", "build-wiki.py"))
build_wiki = importlib.util.module_from_spec(spec)
spec.loader.exec_module(build_wiki)

LINK = re.compile(r"\]\(([^)\s]+)\)")


class Wiki(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.out = tempfile.mkdtemp(prefix="mcsm-wiki-")
        cls.pages = build_wiki.build(cls.out)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.out, ignore_errors=True)

    def read(self, name):
        with open(os.path.join(self.out, name), encoding="utf-8") as f:
            return f.read()

    def test_every_section_is_a_page(self):
        with open(build_wiki.GUIDE, encoding="utf-8") as f:
            sections = re.findall(r'<section class="panel" id="([\w-]+)"', f.read())
        self.assertEqual(sections, list(build_wiki.PAGES), "PAGES lists the guide's sections, in order")
        self.assertEqual(sorted(self.pages), sorted(build_wiki.PAGES.values()))
        self.assertIn("Home", self.pages)
        for name in self.pages:
            with self.subTest(page=name):
                self.assertTrue(os.path.isfile(os.path.join(self.out, name + ".md")))
                self.assertGreater(len(self.pages[name]), 300, "has content")

    def test_links_work(self):
        names = set(self.pages)
        files = sorted(self.pages) + ["_Sidebar", "_Footer"]
        for name in files:
            text = self.read(name + ".md")
            self.assertNotIn("@@LINK", text)
            for target in LINK.findall(text):
                with self.subTest(page=name, link=target):
                    if target.startswith("https://"):
                        continue
                    if target.startswith("images/"):
                        self.assertTrue(os.path.isfile(os.path.join(self.out, target)))
                        continue
                    self.assertIn(target.split("#")[0], names)

    def test_sidebar_and_next_links_cover_every_page(self):
        sidebar = self.read("_Sidebar.md")
        order = list(build_wiki.PAGES.values())
        for name in order:
            self.assertIn(f"]({name})", sidebar)
        for a, b in zip(order, order[1:]):
            with self.subTest(page=a):
                self.assertIn(f"]({b}) ➡️", self.pages[a], "links to the next page")
                self.assertIn(f"Previous: [", self.pages[b])

    def test_nothing_left_from_the_web_page(self):
        allowed = {"br", "kbd", "ins", "p", "b", "img"}
        for name, text in self.pages.items():
            prose = re.sub(r"`[^`]*`|```.*?```", "", text, flags=re.S)
            with self.subTest(page=name):
                self.assertEqual(set(re.findall(r"<([a-z]+)", prose)) - allowed, set())
                self.assertNotIn("class=", prose)
                self.assertNotIn("Show help for", prose)
                self.assertNotIn("Tick these off", prose)

    def test_interactive_parts_become_tables(self):
        settings = self.pages["Every-Setting-Explained"]
        self.assertIn("`max-players`", settings)
        self.assertIn("`allow-cheats`", settings, "the Bedrock settings too")
        self.assertIn("What kind of file do I have?", self.pages["What-Packs-Are"])
        self.assertIn("**Java 21** or newer", self.pages["Older-Versions"])

    def test_footer_has_license(self):
        footer = self.read("_Footer.md")
        self.assertIn("GNU Affero General Public License", footer)
        self.assertIn("not official Minecraft products", footer)


if __name__ == "__main__":
    unittest.main()
