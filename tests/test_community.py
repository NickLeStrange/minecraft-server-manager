# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The files GitHub shows as the project's community standards (code of conduct, contributing
guide, issue forms, pull request template): present, filled in, and linked from the README."""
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
        self.assertIn("Report abuse to GitHub Support", text)
        self.assertNotIn("Report to repository admins", text, "only organizations' repositories have it")

    def test_contributing(self):
        text = read("CONTRIBUTING.md")
        for needed in ("MCSM_USER_SERVICE=1 python3 -m unittest discover tests", "SECURITY.md",
                       "CODE_OF_CONDUCT.md", "core.hooksPath tools/hooks", "AGPL-3.0-or-later"):
            with self.subTest(needed=needed):
                self.assertIn(needed, text)

    def test_issue_forms(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML isn't installed")
        folder = os.path.join(ROOT, ".github", "ISSUE_TEMPLATE")
        forms = sorted(f for f in os.listdir(folder) if f != "config.yml")
        self.assertEqual(forms, ["bug_report.yml", "feature_request.yml"])
        for f in forms:
            with self.subTest(form=f):
                form = yaml.safe_load(read(os.path.join(".github", "ISSUE_TEMPLATE", f)))
                self.assertTrue(form["name"] and form["description"] and form["labels"])
                ids = [item["id"] for item in form["body"] if "id" in item]
                self.assertEqual(len(ids), len(set(ids)), "ids are unique")
                for item in form["body"]:
                    self.assertIn(item["type"], ("markdown", "textarea", "input", "dropdown", "checkboxes"))
                    self.assertIn("attributes", item)
        config = yaml.safe_load(read(".github/ISSUE_TEMPLATE/config.yml"))
        self.assertFalse(config["blank_issues_enabled"])
        self.assertTrue(any("security" in link["url"] for link in config["contact_links"]))

    def test_bug_form_asks_for_no_secrets(self):
        self.assertIn("removed passwords", read(".github/ISSUE_TEMPLATE/bug_report.yml"))

    def test_pull_request_template(self):
        text = read(".github/pull_request_template.md")
        self.assertIn("MCSM_USER_SERVICE=1 python3 -m unittest discover tests", text)
        self.assertIn("VERSION", text)

    def test_linked_from_readme(self):
        readme = read("README.md")
        for f in ("CODE_OF_CONDUCT.md", "CONTRIBUTING.md", "SECURITY.md", "LICENSE"):
            with self.subTest(file=f):
                self.assertIn(f"]({f})", readme)


if __name__ == "__main__":
    unittest.main()
