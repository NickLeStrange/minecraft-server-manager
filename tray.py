# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""A system tray icon for GTK 4, without extra libraries.

GTK 4 has no tray API. Desktops show tray icons through the
StatusNotifierItem D-Bus standard (on Ubuntu, the AppIndicators extension
that is on by default), with the icon's menu described by the
com.canonical.dbusmenu interface. Both are served here with Gio.
"""

import os

from gi.repository import Gio, GLib


def icon_pixmaps(path, sizes=(16, 22, 24, 32, 48, 64)):
    """The icon file drawn at several sizes, as StatusNotifierItem pictures: (width, height,
    ARGB pixels in network byte order). Empty if it can't be drawn."""
    try:
        import gi
        gi.require_version("GdkPixbuf", "2.0")
        from gi.repository import GdkPixbuf
    except (ImportError, ValueError):
        return []
    out = []
    for n in sizes:
        try:
            pb = GdkPixbuf.Pixbuf.new_from_file_at_size(path, n, n)
        except GLib.Error:
            return []
        if not pb.get_has_alpha():
            pb = pb.add_alpha(False, 0, 0, 0)
        w, h, stride = pb.get_width(), pb.get_height(), pb.get_rowstride()
        data = pb.get_pixels()
        argb = bytearray(w * h * 4)
        for y in range(h):
            row = data[y * stride:y * stride + w * 4]
            o = y * w * 4
            argb[o + 0:o + w * 4:4] = row[3::4]   # alpha
            argb[o + 1:o + w * 4:4] = row[0::4]   # red
            argb[o + 2:o + w * 4:4] = row[1::4]   # green
            argb[o + 3:o + w * 4:4] = row[2::4]   # blue
        out.append((w, h, bytes(argb)))
    return out


# The tray host's D-Bus name and path, and where our icon and its menu are published.
WATCHER = "org.kde.StatusNotifierWatcher"
WATCHER_PATH = "/StatusNotifierWatcher"
ITEM_PATH = "/StatusNotifierItem"
MENU_PATH = "/MenuBar"

# The D-Bus interface of a tray icon (StatusNotifierItem), as the tray host expects it.
_ITEM_XML = """
<node>
  <interface name="org.kde.StatusNotifierItem">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionMovieName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="ContextMenu"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="Activate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="SecondaryActivate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="Scroll"><arg name="delta" type="i" direction="in"/><arg name="orientation" type="s" direction="in"/></method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewOverlayIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus"><arg name="status" type="s"/></signal>
  </interface>
</node>
"""

# The D-Bus interface for the icon's right-click menu (dbusmenu).
_MENU_XML = """
<node>
  <interface name="com.canonical.dbusmenu">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg type="i" name="parentId" direction="in"/>
      <arg type="i" name="recursionDepth" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="u" name="revision" direction="out"/>
      <arg type="(ia{sv}av)" name="layout" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="as" name="propertyNames" direction="in"/>
      <arg type="a(ia{sv})" name="properties" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="name" direction="in"/>
      <arg type="v" name="value" direction="out"/>
    </method>
    <method name="Event">
      <arg type="i" name="id" direction="in"/>
      <arg type="s" name="eventId" direction="in"/>
      <arg type="v" name="data" direction="in"/>
      <arg type="u" name="timestamp" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg type="a(isvu)" name="events" direction="in"/>
      <arg type="ai" name="idErrors" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg type="i" name="id" direction="in"/>
      <arg type="b" name="needUpdate" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg type="ai" name="ids" direction="in"/>
      <arg type="ai" name="updatesNeeded" direction="out"/>
      <arg type="ai" name="idErrors" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg type="a(ia{sv})" name="updatedProps"/>
      <arg type="a(ia{sas})" name="removedProps"/>
    </signal>
    <signal name="LayoutUpdated">
      <arg type="u" name="revision"/>
      <arg type="i" name="parent"/>
    </signal>
    <signal name="ItemActivationRequested">
      <arg type="i" name="id"/>
      <arg type="u" name="timestamp"/>
    </signal>
  </interface>
</node>
"""


def tray_available():
    """True if the desktop is showing tray icons right now."""
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        res = bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                            "NameHasOwner", GLib.Variant("(s)", (WATCHER,)), GLib.VariantType("(b)"),
                            Gio.DBusCallFlags.NONE, 2000, None)
        return res.unpack()[0]
    except GLib.Error:
        return False


class TrayIcon:
    """One tray icon with a menu.

    on_activate() runs on a left click. menu_items() returns a list of
    (label, callback or None, enabled) tuples, or None for a separator; it
    is asked again each time the menu opens. on_lost() runs if the desktop
    stops showing tray icons (for example the extension was turned off).
    """

    def __init__(self, app_id, title, icon_name, on_activate, menu_items, on_lost=None,
                 icon_file=None):
        """app_id: a short id for the desktop. title: the name shown. icon_name: an icon from the
        icon theme. icon_file: the icon as a file, also sent as pictures for tray hosts that
        can't find icon_name (it isn't installed when the app runs from its folder). See the
        class text for the callbacks.
        """
        self.app_id, self.title, self.icon_name = app_id, title, icon_name
        self.icon_dir = os.path.dirname(icon_file) if icon_file else ""
        self.pixmaps = icon_pixmaps(icon_file) if icon_file else []
        self.on_activate, self.menu_items, self.on_lost = on_activate, menu_items, on_lost
        self.tooltip = title
        self.bus = None
        self._reg_ids = []
        self._owner_id = 0
        self._watch_id = 0
        self._revision = 1
        self._actions = {}
        self._registered = False
        self.name = f"org.kde.StatusNotifierItem-{os.getpid()}-1"

    # ---- life cycle --------------------------------------------------------
    def start(self):
        """Put the icon in the tray: publish our two D-Bus objects, take a unique bus name, and
        register with the tray host (now, and again whenever the host restarts).
        """
        if self.bus:
            return
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        item = Gio.DBusNodeInfo.new_for_xml(_ITEM_XML).interfaces[0]
        menu = Gio.DBusNodeInfo.new_for_xml(_MENU_XML).interfaces[0]
        self._reg_ids = [
            self.bus.register_object(ITEM_PATH, item, self._item_call, self._item_prop, None),
            self.bus.register_object(MENU_PATH, menu, self._menu_call, self._menu_prop, None),
        ]
        self._owner_id = Gio.bus_own_name_on_connection(self.bus, self.name, Gio.BusNameOwnerFlags.NONE,
                                                        None, None)
        # Register now, and again whenever the tray host (re)appears, e.g. after
        # GNOME Shell restarts.
        self._watch_id = Gio.bus_watch_name_on_connection(
            self.bus, WATCHER, Gio.BusNameWatcherFlags.NONE, self._watcher_appeared, self._watcher_vanished)

    def stop(self):
        """Take the icon out of the tray and release everything start() set up."""
        if not self.bus:
            return
        if self._watch_id:
            Gio.bus_unwatch_name(self._watch_id)
        if self._owner_id:
            Gio.bus_unown_name(self._owner_id)
        for rid in self._reg_ids:
            self.bus.unregister_object(rid)
        self._reg_ids, self._owner_id, self._watch_id = [], 0, 0
        self._registered = False
        self.bus = None

    def _watcher_appeared(self, bus, _name, _owner):
        """The tray host is there (or came back): ask it to show our icon."""
        bus.call(WATCHER, WATCHER_PATH, WATCHER, "RegisterStatusNotifierItem",
                 GLib.Variant("(s)", (self.name,)), None, Gio.DBusCallFlags.NONE, 5000, None,
                 self._registered_cb)

    def _registered_cb(self, bus, res):
        """The tray host answered our registration."""
        try:
            bus.call_finish(res)
            self._registered = True
        except GLib.Error:
            self._registered = False

    def _watcher_vanished(self, _bus, _name):
        """The tray host went away (extension turned off, shell restarted): tell the app."""
        was = self._registered
        self._registered = False
        if was and self.on_lost:
            self.on_lost()

    # ---- updates -----------------------------------------------------------
    def set_tooltip(self, text):
        """Change the text shown when hovering over the icon."""
        if text != self.tooltip:
            self.tooltip = text
            self._emit(ITEM_PATH, "org.kde.StatusNotifierItem", "NewToolTip", None)

    def menu_changed(self):
        """Tell the tray host the menu changed, so it asks for it again."""
        self._revision += 1
        self._emit(MENU_PATH, "com.canonical.dbusmenu", "LayoutUpdated",
                   GLib.Variant("(ui)", (self._revision, 0)))

    def _emit(self, path, iface, name, params):
        """Send a D-Bus signal from one of our objects (ignored if we're not connected)."""
        if self.bus:
            try:
                self.bus.emit_signal(None, path, iface, name, params)
            except GLib.Error:
                pass

    # ---- StatusNotifierItem ------------------------------------------------
    def _item_prop(self, _bus, _sender, _path, _iface, prop):
        """Answer the tray host's questions about the icon (D-Bus property reads)."""
        values = {
            "Category": GLib.Variant("s", "ApplicationStatus"),
            "Id": GLib.Variant("s", self.app_id),
            "Title": GLib.Variant("s", self.title),
            "Status": GLib.Variant("s", "Active"),
            "WindowId": GLib.Variant("i", 0),
            "IconName": GLib.Variant("s", self.icon_name),
            "IconThemePath": GLib.Variant("s", self.icon_dir),
            "IconPixmap": GLib.Variant("a(iiay)", self.pixmaps),
            "OverlayIconName": GLib.Variant("s", ""),
            "OverlayIconPixmap": GLib.Variant("a(iiay)", []),
            "AttentionIconName": GLib.Variant("s", ""),
            "AttentionIconPixmap": GLib.Variant("a(iiay)", []),
            "AttentionMovieName": GLib.Variant("s", ""),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", (self.icon_name, [], self.title, self.tooltip)),
            "ItemIsMenu": GLib.Variant("b", False),
            "Menu": GLib.Variant("o", MENU_PATH),
        }
        return values.get(prop)

    def _item_call(self, _bus, _sender, _path, _iface, method, _params, invocation):
        """The tray host calls Activate on a left click (and SecondaryActivate on a middle click).
        """
        if method in ("Activate", "SecondaryActivate"):
            GLib.idle_add(lambda: (self.on_activate(), False)[1])
        invocation.return_value(None)

    # ---- dbusmenu ------------------------------------------------------------
    def _menu_prop(self, _bus, _sender, _path, _iface, prop):
        """Properties of the menu itself (dbusmenu version 3, left-to-right)."""
        return {
            "Version": GLib.Variant("u", 3),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", []),
        }.get(prop)

    def _items(self):
        """Current menu as [(id, props)], remembering each id's callback."""
        self._actions = {}
        out = []
        for i, entry in enumerate(self.menu_items() or [], start=1):
            if entry is None:
                out.append((i, {"type": GLib.Variant("s", "separator")}))
                continue
            label, cb, enabled = entry
            self._actions[i] = cb
            # A single "_" would mark a keyboard shortcut, so it is doubled to show as a plain
            # underscore.
            out.append((i, {"label": GLib.Variant("s", label.replace("_", "__")),
                            "enabled": GLib.Variant("b", bool(enabled and cb)),
                            "visible": GLib.Variant("b", True)}))
        return out

    def _menu_call(self, _bus, _sender, _path, _iface, method, params, invocation):
        """Answer the tray host's menu requests (the com.canonical.dbusmenu interface).

        GetLayout returns the whole menu as one level of items under item 0. Event/EventGroup
        arrive when an item is clicked. AboutToShow returns True so the host always fetches fresh
        labels.
        """
        if method == "GetLayout":
            items = self._items()
            children = [GLib.Variant("(ia{sv}av)", (i, props, [])) for i, props in items]
            root = (0, {"children-display": GLib.Variant("s", "submenu")}, children)
            invocation.return_value(GLib.Variant("(u(ia{sv}av))", (self._revision, root)))
        elif method == "GetGroupProperties":
            ids = params.unpack()[0]
            items = dict(self._items())
            res = [(i, items[i]) for i in (ids or items.keys()) if i in items]
            invocation.return_value(GLib.Variant("(a(ia{sv}))", (res,)))
        elif method == "GetProperty":
            i, name = params.unpack()
            props = dict(self._items()).get(i, {})
            invocation.return_value(GLib.Variant("(v)", (props.get(name, GLib.Variant("s", "")),)))
        elif method == "Event":
            i, event = params.unpack()[:2]
            if event == "clicked":
                self._run(i)
            invocation.return_value(None)
        elif method == "EventGroup":
            for i, event, *_ in params.unpack()[0]:
                if event == "clicked":
                    self._run(i)
            invocation.return_value(GLib.Variant("(ai)", ([],)))
        elif method == "AboutToShow":
            invocation.return_value(GLib.Variant("(b)", (True,)))  # labels may have changed
        elif method == "AboutToShowGroup":
            ids = params.unpack()[0]
            invocation.return_value(GLib.Variant("(aiai)", (ids, [])))
        else:
            invocation.return_value(None)

    def _run(self, i):
        """Run the callback of a clicked menu item on the main loop."""
        cb = self._actions.get(i)
        if cb:
            GLib.idle_add(lambda: (cb(), False)[1])
