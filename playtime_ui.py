# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The Play Time tab: the hours a server may be played on (playtime.py has the rules, and the
service's scheduler starts and stops the server or kicks players)."""

import copy
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

import client  # noqa: E402
import playtime as PT  # noqa: E402
import schedule as S  # noqa: E402
from core import State  # noqa: E402

MODE_IDS = list(PT.MODES)


def _flat(icon, tip, cb):
    """A small flat icon button for the end of a row."""
    b = Gtk.Button(icon_name=icon, tooltip_text=tip, valign=Gtk.Align.CENTER)
    b.add_css_class("flat")
    b.connect("clicked", lambda *_: cb())
    return b


class SlotDialog(Adw.Dialog):
    """Adding or changing one play time: its days, and from when to when."""

    def __init__(self, view, slot, is_new):
        """view: the PlayTimeView. slot: the play time to change (a new one when is_new)."""
        super().__init__(title="Add a Play Time" if is_new else "Play Time", content_width=480)
        self.view, self.slot, self.is_new = view, slot, is_new
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.close())
        hb.pack_start(cancel)
        ok = Gtk.Button(label="Add" if is_new else "Done")
        ok.add_css_class("suggested-action")
        ok.connect("clicked", lambda *_: self._save())
        hb.pack_end(ok)
        tv.add_top_bar(hb)
        page = Adw.PreferencesPage()
        tv.set_content(page)
        self.set_child(tv)

        g = Adw.PreferencesGroup(title="Days")
        box = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER, margin_top=6, margin_bottom=6)
        self.days = []
        for i, d in enumerate(PT.DAYS):
            b = Gtk.ToggleButton(label=d)
            b.connect("toggled", lambda t: (t.add_css_class if t.get_active() else t.remove_css_class)("suggested-action"))
            b.set_active(i in slot.get("days", []))
            box.append(b)
            self.days.append(b)
        g.add(box)
        quick = Gtk.Box(spacing=6, halign=Gtk.Align.CENTER, margin_top=6)
        for label, days in (("School Days", range(5)), ("Weekend", (5, 6)), ("Every Day", range(7))):
            b = Gtk.Button(label=label)
            b.add_css_class("flat")
            b.connect("clicked", lambda _b, days=tuple(days): [t.set_active(i in days) for i, t in enumerate(self.days)])
            quick.append(b)
        g.add(quick)
        page.add(g)

        g = Adw.PreferencesGroup(title="Time", description=(
            "On the 24-hour clock. A play time that ends earlier than it starts goes on past "
            "midnight (20:00 to 01:00); one ending at 00:00 ends at midnight."))
        self.start = Adw.EntryRow(title="From", text=slot.get("from", "16:00"))
        self.end = Adw.EntryRow(title="To", text=slot.get("to", "19:00"))
        g.add(self.start)
        g.add(self.end)
        page.add(g)

    def _save(self):
        """Check the play time and hand it to the view."""
        new = {"id": self.slot.get("id") or S.new_id(), "days": [i for i, b in enumerate(self.days) if b.get_active()],
               "from": self.start.get_text(), "to": self.end.get_text()}
        try:
            new = PT.clean_slot(new)
        except PT.PlayTimeError as e:
            return self.view.win.toast(str(e))
        if self.view.save_slot(new, self.is_new):
            self.close()


class PlayTimeView(Gtk.Box):
    """The Play Time tab for the selected server."""

    def __init__(self, win):
        """win: the main window."""
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        self.win = win
        self.ctrl = None
        self.page = None
        self._status = None
        self._seen = None

    @property
    def p(self):
        """The server's play time settings."""
        return S.plan(self.ctrl.cfg)["playtime"]

    def load(self, ctrl):
        """Show the play time of this server (None when there are no servers)."""
        self.ctrl = ctrl
        self.rebuild()

    def cfg_changed(self):
        """Someone changed this server's settings: redraw if its play time changed."""
        if self.ctrl and repr(self.p) != self._seen and self.win.get_visible_dialog() is None:
            self.rebuild()

    def _save(self, new):
        """Send the play time settings to the service. Returns True if they were saved."""
        try:
            self.ctrl.call_sync("schedule.set", {"part": "playtime", "value": new})
        except client.ServiceError as e:
            self.win.toast(f"Not saved: {e}")
            GLib.idle_add(lambda: (self.rebuild(), False)[1])
            return False
        self.p.clear()
        self.p.update(new)
        GLib.idle_add(lambda: (self.rebuild(), False)[1])
        return True

    def _change(self, **kw):
        """Save the settings with these changes."""
        new = copy.deepcopy(self.p)
        new.update(kw)
        return self._save(new)

    def save_slot(self, slot, is_new):
        """A play time was added or changed in its dialog."""
        slots = copy.deepcopy(self.p["slots"])
        slots = slots + [slot] if is_new else [slot if s["id"] == slot["id"] else s for s in slots]
        return self._change(slots=slots)

    def _remove_slot(self, slot):
        """Remove a play time (play time is turned off with the last one)."""
        slots = [s for s in self.p["slots"] if s["id"] != slot["id"]]
        self._change(slots=slots, enabled=self.p["enabled"] and bool(slots))

    def _turn_on(self, on):
        """The main switch."""
        if on == self.p["enabled"]:
            return
        if on and not self.p["slots"]:
            self.win.toast("Add a play time first.")
            return GLib.idle_add(lambda: (self.rebuild(), False)[1])
        if self._change(enabled=on) and on and not PT.state(self.p, time.time())[0]:
            if self.p["mode"] == "kick":
                self.win.toast("It's outside play time: players who aren't always allowed are kicked.")
            elif self.ctrl.state == State.RUNNING:
                self.win.toast("It's outside play time: players are warned, then the server stops.")

    # ---- the page ------------------------------------------------------------------
    def rebuild(self):
        """Build the page again from the settings."""
        if self.page is not None:
            self.remove(self.page)
        self.page = Adw.PreferencesPage(vexpand=True)
        self.append(self.page)
        self._status = None
        c = self.ctrl
        if not c:
            return
        p = self.p
        self._seen = repr(p)
        stop = p["mode"] == "stop"

        g = Adw.PreferencesGroup(title="Play time", description=(
            "Choose when this server may be played on, for example to limit children's playing time. "
            "The computer's own clock is used."))
        en = Adw.SwitchRow(title="Only allow play at set times", active=p["enabled"])
        en.connect("notify::active", lambda r, _p: self._turn_on(r.get_active()))
        g.add(en)
        mode = Adw.ComboRow(title="Outside play time", model=Gtk.StringList.new(list(PT.MODES.values())))
        mode.set_selected(MODE_IDS.index(p["mode"]))
        mode.connect("notify::selected", lambda r, _p: MODE_IDS[r.get_selected()] != self.p["mode"]
                     and self._change(mode=MODE_IDS[r.get_selected()]))
        g.add(mode)
        how = Gtk.Label(wrap=True, xalign=0, margin_top=8, label=(
            "The server starts when play time begins. Before it ends, players are warned and see a "
            "countdown, then the server stops. Outside play time it can only be started from this "
            "app (not from the web portal), and then it runs until the end of the next play time."
            if stop else
            "The server keeps running. Before play time ends, players are warned and see a countdown, "
            "then they're kicked. Anyone joining outside play time is kicked straight away, except the "
            "players you always allow below."))
        how.add_css_class("dim-label")
        how.add_css_class("caption")
        self._status = Adw.ActionRow(title="Now", subtitle=self._status_text(), subtitle_lines=2,
                                     icon_name="preferences-system-time-symbolic")
        g.add(self._status)
        g.add(how)
        self.page.add(g)

        add = Gtk.Button(valign=Gtk.Align.CENTER, child=Adw.ButtonContent(icon_name="list-add-symbolic", label="Add"))
        add.add_css_class("flat")
        add.connect("clicked", lambda *_: SlotDialog(self, {"days": [0, 1, 2, 3, 4]}, True).present(self.win))
        g = Adw.PreferencesGroup(title="Play times", header_suffix=add)
        if not p["slots"]:
            r = Adw.ActionRow(title="No play times yet", subtitle="Click Add: for example school days 16:00–19:00, "
                                                                  "and the weekend 09:00–20:00.")
            r.add_css_class("dim-label")
            g.add(r)
        for s in p["slots"]:
            r = Adw.ActionRow(title=PT.describe_slot(s))
            r.add_suffix(_flat("document-edit-symbolic", "Change", lambda s=s: SlotDialog(self, dict(s), False).present(self.win)))
            r.add_suffix(_flat("user-trash-symbolic", "Remove", lambda s=s: self._remove_slot(s)))
            g.add(r)
        self.page.add(g)

        if not stop:
            self.page.add(self._allowed_group())

        g = Adw.PreferencesGroup(title="Before play time ends")
        warn = Adw.EntryRow(title="Warn players this many minutes before (e.g. 15, 5, 1)",
                            text=", ".join(str(w) for w in p["warn"]), show_apply_button=True)
        warn.connect("apply", self._apply_warn)
        g.add(warn)
        ids = [t["id"] for t in self.win.cfg.data["templates"]]
        names = [t["name"] for t in self.win.cfg.data["templates"]]
        wt = Adw.ComboRow(title="Warning message", subtitle="{time} shows how long is left",
                          model=Gtk.StringList.new(names))
        if p.get("warn_template") in ids:
            wt.set_selected(ids.index(p["warn_template"]))
        wt.connect("notify::selected", lambda r, _p: ids and self._change(warn_template=ids[r.get_selected()]))
        g.add(wt)
        cd = Adw.SwitchRow(title="Count down the last 10 seconds in chat", active=p.get("countdown", True))
        cd.connect("notify::active", lambda r, _p: self._change(countdown=r.get_active()))
        g.add(cd)
        ct = Adw.ComboRow(title="Countdown message", subtitle="{seconds} shows the number",
                          model=Gtk.StringList.new(names), sensitive=p.get("countdown", True))
        if p.get("countdown_template") in ids:
            ct.set_selected(ids.index(p["countdown_template"]))
        ct.connect("notify::selected", lambda r, _p: ids and self._change(countdown_template=ids[r.get_selected()]))
        g.add(ct)
        if stop:
            bk = Adw.SwitchRow(title="Back up when play time ends", active=p.get("backup", True),
                               subtitle="Once the server has stopped. What's backed up is chosen in the "
                                        "Schedule tab, under Backup when restarting.")
            bk.connect("notify::active", lambda r, _p: self._change(backup=r.get_active()))
            g.add(bk)
        self.page.add(g)

        g = Adw.PreferencesGroup()
        note = Gtk.Label(wrap=True, xalign=0, label=(
            "Scheduled restarts carry on in play time; one that falls when play time ends is skipped. "
            "Like the other schedules, play time only works while this app is running. To keep it going "
            "without the window, turn on Run in Background (System Tray) in the ☰ menu."))
        note.add_css_class("dim-label")
        note.add_css_class("caption")
        g.add(note)
        self.page.add(g)

    def _allowed_group(self):
        """The players who are never kicked (mode "kick")."""
        g = Adw.PreferencesGroup(title="Always allowed", description=(
            "These players can stay on and join outside play time, for example a parent who plays too."))
        if (self.ctrl.props.get("online-mode") or "true").strip().lower() == "false":
            g.add(Adw.ActionRow(title="Anyone can use any name on this server",
                                subtitle="Online mode is off in Settings, so players aren't checked with their "
                                         "accounts: someone could join with an allowed player's name.",
                                icon_name="dialog-warning-symbolic"))
        entry = Adw.EntryRow(title="Add a player (press Enter)", show_apply_button=True)

        def add(*_):
            """Add the name typed."""
            name = entry.get_text().strip()
            if name:
                self._change(allowed=self.p["allowed"] + [name])
        entry.connect("apply", add)
        entry.connect("entry-activated", add)
        g.add(entry)
        for n in self.p["allowed"]:
            r = Adw.ActionRow(title=n, use_markup=False)
            r.add_suffix(_flat("user-trash-symbolic", "Remove",
                               lambda n=n: self._change(allowed=[x for x in self.p["allowed"] if x != n])))
            g.add(r)
        return g

    def _apply_warn(self, row):
        """Check and save the warning minutes."""
        try:
            ws = S.parse_minutes(row.get_text())
        except ValueError as e:
            row.add_css_class("error")
            return self.win.toast(f"“{e}” isn't a number of minutes.")
        row.remove_css_class("error")
        self._change(warn=ws)

    def _status_text(self):
        """What's going on now, for the "Now" row."""
        c = self.ctrl
        info = self.win.scheduler.play(c)
        text = PT.status_text(self.p, time.time())
        if not info.get("on"):
            return text
        left = self.win.scheduler.play_left(c)
        if left is not None:
            m, s = divmod(int(left), 60)
            return text + f" Players are being warned: {m}:{s:02d} left."
        ends = info.get("ends")
        if self.p["mode"] == "kick" and not info.get("open"):
            return text + " Players who aren't always allowed are kicked."
        if ends and c.state == State.RUNNING:
            what = "The server stops" if self.p["mode"] == "stop" else "Players are kicked"
            return text + f" {what} {PT.say_when(ends, time.time())}."
        return text

    def refresh(self):
        """Update the "Now" row (called every second)."""
        if self._status is not None and self.ctrl is not None:
            self._status.set_subtitle(self._status_text())
