# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The files GitHub shows as the project's community standards: present, filled in, and linked
from the README."""
import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return f.read()


class Community(unittest.TestCase):
    def test_code_of_conduct(self):
        text = read("CODE_OF_CONDUCT.md")
        self.assertTrue(text.startswith("# Contributor Covenant Code of Conduct"))
        self.assertIn("version 2.1", text)
        self.assertNotIn("[INSERT", text, "the contact method is filled in")
        self.assertNotIn("+++", text, "no website front matter")
        self.assertIn("## How to report", text)
        self.assertIn("Report to repository admins", text)

    def test_linked_from_readme(self):
        readme = read("README.md")
        for f in ("CODE_OF_CONDUCT.md", "SECURITY.md", "LICENSE"):
            with self.subTest(file=f):
                self.assertIn(f"]({f})", readme)


if __name__ == "__main__":
    unittest.main()
