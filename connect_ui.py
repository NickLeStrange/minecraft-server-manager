# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""How players connect (on the Players tab): the server's addresses and ports, each with a copy
button. netinfo.py finds them; the public address is looked up by the service, only when the
Look Up button is pressed."""

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gtk  # noqa: E402

import netinfo  # noqa: E402


def join(host, port, java):
    """What a player types: Java takes "address:port" in one box ([..] around IPv6), Bedrock
    takes the address alone (the port has its own box). port is ignored for Bedrock."""
    if not java:
        return host
    if ":" in host:
        host = f"[{host}]"
    return f"{host}:{port}"


class ConnectGroup(Adw.PreferencesGroup):
    """The "How players connect" group: one row per address, with copy buttons."""

    def __init__(self, win):
        """win: the main window (for its service connection and toasts)."""
        super().__init__(title="How players connect")
        self.win = win
        self.ctrl = None
        self.public = None       # the public address, once looked up
        self._rows = []

    def _copy(self, text, what):
        """Put text on the clipboard."""
        self.get_clipboard().set(text)
        self.win.toast(f"Copied {what}: {text}")

    def _row(self, title, value, copy_text=None, what=None, sub=None):
        """Add a row showing value, with a copy button (copying copy_text, or value)."""
        r = Adw.ActionRow(title=title, subtitle=value if sub is None else sub)
        r.set_use_markup(False)
        r.set_subtitle_selectable(True)
        r.add_css_class("property")
        if copy_text is not False:
            text = copy_text or value
            b = Gtk.Button(icon_name="edit-copy-symbolic", valign=Gtk.Align.CENTER,
                           tooltip_text=f"Copy {text}")
            b.add_css_class("flat")
            b.connect("clicked", lambda *_: self._copy(text, what or title.lower()))
            r.add_suffix(b)
        self.add(r)
        self._rows.append(r)
        return r

    def refresh(self, c):
        """Show a server's addresses (c: its RemoteController, or None)."""
        self.ctrl = c
        for r in self._rows:
            self.remove(r)
        self._rows = []
        if c is None:
            return
        java = c.is_java
        a = netinfo.addresses(c.cfg["type"], c.props)
        proto, port, _ = a["ports"][0]
        if java:
            self.set_description("In Minecraft: Multiplayer → Add Server, and paste the address "
                                 "(the port is the number after the colon).")
        else:
            self.set_description("In Minecraft: Play → Servers → Add Server: paste the address in "
                                 "Server Address and the port in Port.")
        if a["lan"]:
            title = "On this network" + (" (server-ip)" if a["bound"] else "")
            self._row(title, join(a["lan"], port, java), what="local address")
        else:
            self._row("On this network", None, False,
                      sub="This computer isn't connected to a network.")
        if not java:
            v6 = a["ports"][1][1]
            self._row("Port", str(port), what="port",
                      sub=f"{port} ({proto}); {v6} for IPv6")
        if a["host"] and not a["bound"]:
            r = self._row("Computer name", join(a["host"], port, java), what="computer name")
            r.set_tooltip_text("Works on most computers, phones and consoles on this network, even when "
                               "the computer's address changes. If it doesn't, use the address above.")
        if a["ipv6"] and not a["bound"]:
            v6port = port if java else a["ports"][1][1]
            shown = join(a["ipv6"], v6port, java) if java else a["ipv6"]
            r = self._row("IPv6", shown, what="IPv6 address",
                          sub=shown if java else f"{shown} · port {v6port}")
            r.set_tooltip_text("This computer's own internet (IPv6) address. Players whose internet has "
                               "IPv6 can use it from anywhere, if the router lets the port through.")
        self._public_row(java, port)
        fw = f"sudo ufw allow {port}/{proto.lower()}"
        v6 = "" if java else f" (and {proto} {a['ports'][1][1]} for IPv6)"
        r = self._row("From outside your network", None, fw, what="firewall command",
                      sub=f"Forward {proto} port {port}{v6} on your router to {a['lan'] or 'this computer'}. "
                          f"If the ufw firewall is on, allow it: {fw}")
        r.set_tooltip_text("The copy button copies the firewall command.")

    def _public_row(self, java, port):
        """The internet address row: a Look Up button until it's been looked up."""
        if self.public:
            r = self._row("On the internet", join(self.public, port, java), what="internet address")
            r.set_tooltip_text("Your network's public address. Players outside your network use it once "
                               "the port is forwarded on your router. It can change: home internet "
                               "addresses often do.")
            return
        r = self._row("On the internet", None, False,
                      sub="Look up your network's public address (asks api.ipify.org)")
        b = Gtk.Button(label="Look Up", valign=Gtk.Align.CENTER)
        b.add_css_class("flat")

        def done(ok, res):
            """Show the address, or why it couldn't be found."""
            b.set_sensitive(True)
            if not ok:
                self.win.toast(str(res))
                return
            self.public = res["ip"]
            self.refresh(self.ctrl)

        def look_up(*_):
            """Ask the service."""
            b.set_sensitive(False)
            self.win.client.call("net.public_ip", {}, done)
        b.connect("clicked", look_up)
        r.add_suffix(b)
