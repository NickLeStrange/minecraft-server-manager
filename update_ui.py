# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Updating a server to the newest official version, step by step: what's new and what may stop
working, a backup first (suggested), the update, and a start to check that it works. The service
does the work (actions server.update_check, backups.create, server.update, server.check_start);
nothing happens unless the user goes on at each step."""

import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk, Pango  # noqa: E402

from core import State  # noqa: E402

ICON_OK = "emblem-ok-symbolic"
ICON_WARN = "dialog-warning-symbolic"
ICON_ERROR = "dialog-error-symbolic"
ICON_INFO = "dialog-information-symbolic"


def _label(text, css=(), **kw):
    """A wrapping label."""
    kw.setdefault("wrap", True)
    lab = Gtk.Label(label=text, xalign=kw.pop("xalign", 0), **kw)
    for c in css:
        lab.add_css_class(c)
    return lab


def _row(title, subtitle, icon):
    """A read-only row with an icon."""
    r = Adw.ActionRow(title=title, subtitle=subtitle or "")
    r.set_use_markup(False)
    r.set_subtitle_selectable(True)
    img = Gtk.Image(icon_name=icon)
    if icon == ICON_WARN:
        img.add_css_class("warning")
    elif icon == ICON_ERROR:
        img.add_css_class("error")
    elif icon == ICON_OK:
        img.add_css_class("success")
    r.add_prefix(img)
    return r


class UpdateDialog(Adw.Dialog):
    """The "Update Server" dialog: one step at a time, each started by the user."""

    def __init__(self, win, ctrl):
        """win: the main window; ctrl: the server's client.RemoteController."""
        super().__init__(title=f"Update {ctrl.cfg['name']}", content_width=580, content_height=640)
        self.win, self.c = win, ctrl
        self.info = None        # the answer of server.update_check
        self.after = None       # what to do when the server has stopped (see _stop_then)
        self.progress = None    # the progress bar showing, if any
        self.live = None        # the label showing the newest console line, if any
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        self.scroll = Gtk.ScrolledWindow(hscrollbar_policy=Gtk.PolicyType.NEVER, vexpand=True)
        tv.set_content(self.scroll)
        self.buttons = Gtk.Box(spacing=8, halign=Gtk.Align.END, margin_top=10, margin_bottom=12,
                               margin_start=18, margin_end=18)
        tv.add_bottom_bar(self.buttons)
        self.set_child(tv)
        ctrl.connect(self._on_event)
        self.connect("closed", lambda *_: ctrl.disconnect(self._on_event))
        self._check()

    # ---- building a step -------------------------------------------------------
    def _page(self, title, text, icon=None):
        """Start a new step: clear the dialog and show its title and text. Returns the box to add
        the rest to."""
        self.progress = self.live = None
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14, margin_start=18, margin_end=18,
                      margin_top=12, margin_bottom=12)
        if icon:
            box.append(Gtk.Image(icon_name=icon, pixel_size=48, margin_top=6))
        box.append(_label(title, ("title-2",), xalign=0.5 if icon else 0, justify=Gtk.Justification.CENTER
                          if icon else Gtk.Justification.LEFT))
        if text:
            box.append(_label(text, xalign=0.5 if icon else 0,
                              justify=Gtk.Justification.CENTER if icon else Gtk.Justification.LEFT))
        self.scroll.set_child(box)
        while (b := self.buttons.get_first_child()) is not None:
            self.buttons.remove(b)
        return box

    def _button(self, label, cb, style=None):
        """Add a button at the bottom."""
        b = Gtk.Button(label=label)
        if style:
            b.add_css_class(style)
        b.connect("clicked", lambda *_: cb())
        self.buttons.append(b)
        return b

    def _busy(self, title, text, progress=False):
        """A step that waits: a spinner (or a progress bar) and nothing to click but Close."""
        box = self._page(title, text)
        if progress:
            self.progress = Gtk.ProgressBar(show_text=True, text="Starting…")
            box.append(self.progress)
        else:
            box.append(Adw.Spinner(height_request=40, halign=Gtk.Align.CENTER))
        self._button("Close", self.close).set_tooltip_text(
            "Close this window. What's running carries on, and the console shows how it goes.")
        return box

    def _failed(self, title, err, retry):
        """Something went wrong: say what, and offer to try again."""
        self._page(title, str(err), ICON_ERROR)
        self._button("Close", self.close)
        self._button("Try Again", retry, "suggested-action")

    # ---- events from the server -----------------------------------------------
    def _on_event(self, ctrl, what, data):
        """Progress of the backup or download, the newest console line, and the server stopping."""
        if what == "progress" and self.progress is not None:
            done, total, text = data
            if total:
                self.progress.set_fraction(min(done / total, 1.0))
            else:
                self.progress.pulse()
            self.progress.set_text(text)
        elif what == "log" and self.live is not None:
            self.live.set_text(data[0][:300])
        elif what == "state" and self.after and ctrl.state == State.STOPPED and not ctrl.running:
            after, self.after = self.after, None
            GLib.idle_add(lambda: (after(), False)[1])

    def _stop_then(self, after):
        """Stop the server (if it's running), then call after()."""
        if self.c.state == State.STOPPED:
            return after()
        self.after = after
        self._busy("Stopping the server…", "It saves the world and stops. This takes a moment.")
        self.c.call("server.stop", on_done=lambda ok, r: None if ok else self._failed(
            "The server didn't stop", r, lambda: self._stop_then(after)))

    # ---- 1. is there a newer version? -------------------------------------------
    def _check(self):
        """Ask the service whether a newer version is out."""
        self._busy("Checking for a newer version…", "Asking Mojang for the newest official server.")

        def done(ok, res):
            """Show what was found."""
            if not ok:
                return self._failed("Couldn't check for a newer version", res, self._check)
            self.info = res
            if res["newer"]:
                self._about()
            else:
                self._page("This server is up to date",
                           f"It runs version {res['current']}, the newest"
                           f"{' preview' if res['channel'] == 'preview' else ''} version.", ICON_OK)
                self._button("Close", self.close, "suggested-action")
        self.c.call("server.update_check", on_done=done)

    # ---- 2. what changes, and what may stop working ---------------------------------
    def _about(self):
        """Version X is out: what updating means, before anything is done."""
        i, java = self.info, self.c.is_java
        cur = i["current"] or "an unknown version"
        box = self._page(f"Version {i['latest']} is out",
                         f"This server runs {cur}. Updating replaces the server software with the official "
                         f"{'Java Edition' if java else 'Bedrock'} {i['latest']}. The world and the settings stay "
                         "where they are. It's up to you: nothing changes until you go on.")
        g = Adw.PreferencesGroup(title="Before you update")
        g.add(_row("A world can't go back to an older version",
                   f"Once {i['latest']} has opened the world, {cur} can't open it any more. A backup (next "
                   "step) lets you go back.", ICON_WARN))
        packs = i.get("packs") or []
        what = "Data packs and resource packs" if java else "Add-ons (behavior and resource packs)"
        g.add(_row(f"{what} may stop working",
                   (f"In use: {', '.join(packs)}. " if packs else "None are in use now. ") +
                   "Packs made for an older version can stop working or keep the server from starting. "
                   "After updating, the app checks them: those made for another version are turned off "
                   "(you can turn them on again in the Packs tab), and a newer version of them may be out.",
                   ICON_WARN))
        if i.get("kits"):
            g.add(_row(f"Kits are updated for you ({i['kits']})",
                       "They're written again for the new version, in the background.", ICON_OK))
        need, found = i.get("java_required"), i.get("java_found")
        if java and need and (not found or found < need):
            g.add(_row(f"Version {i['latest']} needs Java {need}",
                       (f"This computer has Java {found}. " if found else "") +
                       "After updating, install it with the Install Java button that appears.", ICON_WARN))
        if self.c.state != State.STOPPED:
            n = i.get("players") or len(self.c.players)
            g.add(_row("The server will be stopped",
                       "It's running" + (f", with {n} player{'s' if n != 1 else ''} online" if n else "") +
                       ". It has to stop to update; you start it again at the end.", ICON_INFO))
        if i.get("channel") == "preview":
            g.add(_row("A preview version", "This server runs Bedrock previews, so it's updated to the "
                       "newest preview. Previews can have bugs.", ICON_INFO))
        box.append(g)
        self._button("Cancel", self.close)
        self._button("Continue", self._backup_offer, "suggested-action")

    # ---- 3. a backup first (suggested) ------------------------------------------
    def _backup_offer(self):
        """Suggest a backup of the world and settings."""
        box = self._page("Back up first?",
                         "Recommended. A backup of the world and settings lets you go back to "
                         f"{self.info['current'] or 'this version'} if the update doesn't go well "
                         "(Settings → Restore a backup).", "drive-harddisk-symbolic")
        if self.c.state != State.STOPPED:
            box.append(_label("The server is stopped first, so the world is fully saved.",
                              ("dim-label",), xalign=0.5, justify=Gtk.Justification.CENTER))
        self._button("Cancel", self.close)
        self._button("Skip the Backup", lambda: self._stop_then(self._ready))
        self._button("Back Up", lambda: self._stop_then(self._backup), "suggested-action")

    def _backup(self):
        """Make the backup."""
        self._busy("Backing up…", "Saving and checking a copy of the world and settings.", progress=True)

        def done(ok, res):
            """Backed up: the user goes on when ready."""
            if not ok:
                self._page("The backup failed", f"{res}\n\nYou can try again, or update without a backup.",
                           ICON_ERROR)
                self._button("Cancel", self.close)
                self._button("Update Without a Backup", self._ready)
                self._button("Try Again", self._backup, "suggested-action")
                return
            self._page("Backup saved and checked", str(res or ""), ICON_OK)
            self._ready_buttons()
        self.c.call("backups.create", {"world": True, "config": True}, done)

    def _ready(self):
        """No backup: one last look before updating."""
        self._page(f"Update to {self.info['latest']}?",
                   "The new server software is downloaded and installed. The world and settings stay.",
                   "software-update-available-symbolic")
        self._ready_buttons()

    def _ready_buttons(self):
        """Cancel, or go on and update."""
        self._button("Cancel", self.close)
        self._button(f"Update to {self.info['latest']}", self._update, "suggested-action")

    # ---- 4. the update ------------------------------------------------------------
    def _update(self):
        """Download and install the new version."""
        if self.c.state != State.STOPPED:
            return self._stop_then(self._update)
        self._busy(f"Updating to {self.info['latest']}…", "Downloading the official server.", progress=True)

        def done(ok, res):
            """Updated (or not): say what changed."""
            if not ok:
                return self._failed("The update failed", f"{res}\n\nThe server wasn't changed.", self._update)
            self._updated(res)
        self.c.call("server.update", {"version": self.info["latest"]}, done)

    def _updated(self, res):
        """Updated: what was done, and the start to check it."""
        box = self._page(f"Updated to {res.get('version') or self.info['latest']}",
                         "Next, start the server and check that it works. The first start after an update "
                         "can take a few minutes: the server brings the world up to date.", ICON_OK)
        g = Adw.PreferencesGroup()
        g.add(_row("The world and settings are kept", None, ICON_OK))
        if res.get("kits"):
            g.add(_row(f"Kits updated for the new version ({res['kits']})", None, ICON_OK))
        for name, why in res.get("packs_off") or []:
            g.add(_row(f"{name} was made for another version",
                       f"{why} It's turned off when the server starts. Turn it on again in the Packs tab to "
                       "try it anyway, or look for a newer version of it.", ICON_WARN))
        need = res.get("java_required")
        found = self.info.get("java_found")
        if need and self.info.get("java_required") == need and (not found or found < need):
            r = _row(f"Java {need} is needed", "Install it before starting the server.", ICON_WARN)
            b = Gtk.Button(label="Install Java…", valign=Gtk.Align.CENTER)
            b.connect("clicked", lambda *_: (self.close(), self.win.install_java()))
            r.add_suffix(b)
            g.add(r)
        box.append(g)
        play = self.win.scheduler.play(self.c)
        if play.get("on") and play.get("mode") == "stop" and not play.get("open"):
            box.append(_label("It's outside play time: started now, the server runs until play time ends.",
                              ("dim-label",)))
        self._button("Not Now", self.close)
        self._button("Start and Check", self._start_check, "suggested-action")

    # ---- 5. start it, to check it works -----------------------------------------
    def _start_check(self):
        """Start the server and wait until it's running or has stopped."""
        t0 = time.monotonic()
        box = self._busy("Starting the server…", "The newest line of its console:")
        self.live = _label("…", ("monospace", "dim-label"), ellipsize=Pango.EllipsizeMode.END, wrap=False)
        box.append(self.live)
        clock = _label("", ("dim-label", "caption"), xalign=0.5)
        box.append(clock)

        def tick():
            """Show how long it's taking."""
            if self.live is None:
                return False
            clock.set_text(f"{int(time.monotonic() - t0)} s")
            return True
        GLib.timeout_add_seconds(1, tick)
        self.c.call("server.check_start", on_done=lambda ok, res: self._report(res) if ok else self._failed(
            "The server couldn't start", res, self._start_check))

    def _report(self, res):
        """How the start went: the warnings and errors it printed, to check."""
        lines = res.get("lines") or []
        errors = [t for t, tag in lines if tag == "error"]
        warns = [t for t, tag in lines if tag != "error"]
        if res.get("ok"):
            title = f"The server started in {res.get('seconds', 0)} s"
            text = ("It printed no warnings or errors." if not lines else
                    f"It printed {len(errors)} error{'s' if len(errors) != 1 else ''} and {len(warns)} "
                    f"warning{'s' if len(warns) != 1 else ''} while starting. Many are harmless, but have a look: "
                    "they say if something (often a pack) didn't load.")
            icon = ICON_OK if not errors else ICON_WARN
        else:
            title = "The server didn't start"
            text = res.get("reason") or "See its console."
            icon = ICON_ERROR
        box = self._page(title, text, icon)
        if res.get("kits") and "kits_ready" in res:
            g = Adw.PreferencesGroup()
            g.add(_row("Kits are ready" if res["kits_ready"] else "Kits aren't working yet",
                       None if res["kits_ready"] else "The console says why.",
                       ICON_OK if res["kits_ready"] else ICON_WARN))
            box.append(g)
        if lines:
            g = Adw.PreferencesGroup(title="Errors and warnings while starting")
            for text, tag in lines[-100:]:
                r = _row(text[:200], None, ICON_ERROR if tag == "error" else ICON_WARN)
                r.set_title_lines(3)
                r.set_tooltip_text(text)
                g.add(r)
            box.append(g)

        def console():
            """Show the console."""
            self.close()
            self.win.stack.set_visible_child_name("console")
        self._button("Open the Console", console)
        if res.get("ok"):
            self._button("Stop the Server", lambda: (self.c.call("server.stop"), self.close()))
            self._button("Done", self.close, "suggested-action")
        else:
            self._button("Restore a Backup…", lambda: (self.close(), self.win.open_restore()))
            self._button("Close", self.close, "suggested-action")
