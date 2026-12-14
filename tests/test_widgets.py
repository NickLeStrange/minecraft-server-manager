# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The window's own widget classes don't replace GTK's methods by accident (a KitsView.remove(kit,
dialog) once hid Gtk.Box.remove(child), so the Kits tab couldn't redraw)."""
import importlib
import inspect
import os
import sys
import unittest

os.environ.setdefault("MCSM_USER_SERVICE", "1")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

MODULES = ["app", "connect_ui", "kits_ui", "playtime_ui", "restore_ui", "remote_ui", "schedule_ui", "users_ui"]
ALLOWED = {("app", "Graph", "set_data")}     # GObject's old set_data, which GTK never calls


class Widgets(unittest.TestCase):
    def test_no_gtk_method_replaced(self):
        try:
            import gi
            gi.require_version("Gtk", "4.0")
            gi.require_version("Adw", "1")
            from gi.repository import GObject
        except (ImportError, ValueError) as e:
            self.skipTest(f"no GTK 4 here: {e}")
        clashes = []
        for name in MODULES:
            mod = importlib.import_module(name)
            for cname, cls in inspect.getmembers(mod, inspect.isclass):
                if cls.__module__ != name or not issubclass(cls, GObject.Object):
                    continue
                base = next(b for b in cls.__mro__[1:] if b.__module__.startswith("gi."))
                for meth, v in vars(cls).items():
                    if callable(v) and not meth.startswith(("_", "do_")) and hasattr(base, meth) \
                            and (name, cname, meth) not in ALLOWED:
                        clashes.append(f"{name}.{cname}.{meth} hides {base.__name__}.{meth}")
        self.assertEqual(clashes, [])


if __name__ == "__main__":
    unittest.main()
