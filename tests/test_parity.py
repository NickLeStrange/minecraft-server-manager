# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The web portal must be able to do everything the desktop app can (feature parity).

Every action the service offers is something the app can do. This fails if one isn't used by
the portal's page (portal/app.js), unless it's listed below with the reason it doesn't belong
there. When the app gains a feature, add an action for it as usual, then give the portal a way
to use it too, or this test fails.

Also checks that the portal's own extra actions are real actions, so a renamed action can't
leave the portal calling something that's gone.

Run: python3 -m unittest discover tests
"""

import ast
import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import actions  # noqa: E402
import service  # noqa: E402,F401 - registers the service's own actions

# Actions the portal doesn't use, and why.
NOT_IN_PORTAL = {
    "service.hello": "the desktop app's handshake with the service (the portal has its own sign-in)",
    "service.stop": "stops the desktop app's own service; refused from the portal",
    "service.identify": "for the set-up helper, run as root",
    "portal.apply": "for the set-up helper, run as root",
    "server.note": "the desktop app writing its own notes in a console",
    "server.props.get": "the portal gets server.properties in the snapshot and with each change",
    "server.snapshot": "the portal gets a whole new snapshot when its event stream reconnects",
}


def portal_calls():
    """The action names the portal's page calls (string literals passed to call/act)."""
    with open(os.path.join(ROOT, "portal", "app.js"), encoding="utf-8") as f:
        js = f.read()
    return set(re.findall(r"""\b(?:call|act)\(\s*["']([a-z_.]+)["']""", js))


class Parity(unittest.TestCase):
    """See the module text."""

    def test_every_action_is_in_the_portal(self):
        """Each action is used by the portal or listed in NOT_IN_PORTAL."""
        used = portal_calls()
        missing = sorted(set(actions.ACTIONS) - used - set(NOT_IN_PORTAL))
        self.assertEqual(missing, [], "These actions have no way to be used in the web portal "
                                      "(portal/app.js). Add them there, or to NOT_IN_PORTAL with a reason.")

    def test_portal_calls_real_actions(self):
        """Everything the portal calls exists."""
        unknown = sorted(portal_calls() - set(actions.ACTIONS))
        self.assertEqual(unknown, [], "The portal calls actions that don't exist.")

    def test_exceptions_are_current(self):
        """NOT_IN_PORTAL doesn't list actions that are gone or that the portal now uses."""
        stale = sorted(n for n in NOT_IN_PORTAL if n not in actions.ACTIONS or n in portal_calls())
        self.assertEqual(stale, [], "Take these out of NOT_IN_PORTAL.")

    def test_every_permission_can_be_given(self):
        """Each permission a user can be given is shown in the portal's user editor ("view"
        comes with every account)."""
        with open(os.path.join(ROOT, "portal", "app.js"), encoding="utf-8") as f:
            js = f.read()
        order = re.search(r"PERM_ORDER = \[(.*?)\]", js, re.S).group(1)
        shown = set(re.findall(r'"([a-z.]+)"', order))
        self.assertEqual(sorted(set(actions.PERMS) - shown - {"view"}), [], "Add these permissions to PERM_ORDER in portal/app.js.")

    def _app_users_ui(self, name):
        """A constant from users_ui.py, read from its source (it needs GTK to import)."""
        with open(os.path.join(ROOT, "users_ui.py"), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        for node in tree.body:
            if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == name for t in node.targets):
                return ast.literal_eval(node.value)
        raise AssertionError(f"{name} not found in users_ui.py")

    def test_every_permission_can_be_given_in_the_app(self):
        """The same in the app's user editor (Remote Access → Users), with a title for each."""
        shown = {k for _title, keys in self._app_users_ui("PERM_GROUPS") for k in keys}
        self.assertEqual(sorted(set(actions.PERMS) - shown - {"view"}), [],
                         "Add these permissions to PERM_GROUPS in users_ui.py.")
        titles = self._app_users_ui("PERM_TITLES")
        self.assertEqual(sorted(shown - set(titles)), [], "Add these to PERM_TITLES in users_ui.py.")

    def test_activity_log_says_what_happened(self):
        """Every action written to the activity log has words for it, in the app and the portal."""
        logged = {n for n, a in actions.ACTIONS.items()
                  if (callable(a.perm) or a.perm not in actions.QUIET_PERMS) and n not in actions.NO_AUDIT}
        app_text = self._app_users_ui("ACTION_TEXT")
        self.assertEqual(sorted(logged - set(app_text)), [], "Add these to ACTION_TEXT in users_ui.py.")
        with open(os.path.join(ROOT, "portal", "app.js"), encoding="utf-8") as f:
            js = f.read()
        block = re.search(r"const ACTION_TEXT = \{(.*?)\};", js, re.S).group(1)
        portal_text = set(re.findall(r'"([a-z_.]+)":', block))
        self.assertEqual(sorted(logged - portal_text), [], "Add these to ACTION_TEXT in portal/app.js.")


if __name__ == "__main__":
    unittest.main()
