# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The Schedule tab: message templates, repeating messages, scheduled restarts and backups."""

import os
import time
from datetime import datetime

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gio, GLib, Gtk, Pango  # noqa: E402

import client  # noqa: E402
import core  # noqa: E402
import schedule as S  # noqa: E402
from core import State  # noqa: E402

_css_done = False


def _install_css():
    """Add this module's styles once: the dark chat-like editor and the colour swatches."""
    global _css_done
    if _css_done:
        return
    _css_done = True
    css = """
    textview.mc-chat, textview.mc-chat text { background-color: #26262b; color: #ffffff; }
    textview.mc-chat { padding: 10px; border-radius: 8px; font-size: 1.1em; }
    .mc-swatch { min-width: 22px; min-height: 22px; border-radius: 5px;
                 border: 1px solid alpha(currentColor, 0.3); }
    .mc-chip { min-width: 14px; min-height: 14px; border-radius: 4px; border: 1px solid alpha(currentColor, 0.3); }
    """
    for name, _code, hexc, _label in S.COLORS:
        css += f".mc-c-{name} {{ background-color: {hexc}; }}\n"
    prov = Gtk.CssProvider()
    prov.load_from_string(css)
    Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), prov,
                                              Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)


def _alert(parent, heading, body, ok_label=None, on_ok=None, destructive=False):
    """Show a message dialog. With ok_label it asks a question and runs on_ok() if the user agrees
    (destructive=True makes the button red); without it, it's just an OK message.
    """
    d = Adw.AlertDialog(heading=heading, body=body)
    if ok_label:
        d.add_response("cancel", "Cancel")
        d.add_response("ok", ok_label)
        d.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE if destructive
                                  else Adw.ResponseAppearance.SUGGESTED)
        d.connect("response", lambda _d, r: on_ok() if r == "ok" and on_ok else None)
    else:
        d.add_response("ok", "OK")
    d.present(parent)


def _when(ts):
    """'today at 04:00 (in 3 h 12 min)'."""
    if ts is None:
        return None
    d = datetime.fromtimestamp(ts)
    today = datetime.now().date()
    day = ("today" if d.date() == today else "tomorrow" if (d.date() - today).days == 1
           else d.strftime("%A %d %B"))
    left = max(0, int(ts - time.time()))
    h, rem = divmod(left, 3600)
    m = rem // 60
    rel = f"{h} h {m} min" if h else f"{m} min" if m else f"{left} s"
    return f"{day} at {d.strftime('%H:%M')} (in {rel})"


# --------------------------------------------------------------------------
# Template editor
# --------------------------------------------------------------------------

class TemplateEditor(Adw.Dialog):
    """The dialog for writing a message template.

    The text lives in a Gtk.TextView whose tags mirror Minecraft's formatting: one tag per style
    (bold, italic, underlined, strikethrough, obfuscated) and one per colour ("c:red"…). runs()
    turns the tagged text into the list of {"text", "color", "bold"…} parts that schedule.py
    sends. self.cur is the style for the next typed text, like the current style in a word
    processor.
    """
    def __init__(self, win, template, on_save):
        """template: the template to edit (a copy is edited). on_save(template) is called with the
        result.
        """
        super().__init__(title="Message Template", content_width=640, content_height=560)
        _install_css()
        self.win, self.on_save = win, on_save
        self.tpl = dict(template)
        self.cur = {"color": None, **{s: False for s in S.STYLES}}
        self._busy = False

        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.close())
        hb.pack_start(cancel)
        save = Gtk.Button(label="Save")
        save.add_css_class("suggested-action")
        save.connect("clicked", lambda *_: self._save())
        hb.pack_end(save)
        tv.add_top_bar(hb)

        page = Adw.PreferencesPage()
        g = Adw.PreferencesGroup()
        self.name_row = Adw.EntryRow(title="Name (only you see this)", text=self.tpl.get("name", ""))
        g.add(self.name_row)
        self.show_row = Adw.ComboRow(title="Show it as", model=Gtk.StringList.new([s[1] for s in S.SHOW]))
        keys = [s[0] for s in S.SHOW]
        self.show_row.set_selected(keys.index(self.tpl.get("show", "chat")) if self.tpl.get("show") in keys else 0)
        g.add(self.show_row)
        page.add(g)

        g2 = Adw.PreferencesGroup(title="Message",
                                  description="Select text and pick a colour or style, or pick them first and "
                                              "then type.")
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        box.append(self._toolbar())
        self.view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, accepts_tab=False,
                                 input_hints=Gtk.InputHints.NO_EMOJI, height_request=130)
        self.view.add_css_class("mc-chat")
        self.buf = self.view.get_buffer()
        for s in S.STYLES:
            props = {"bold": {"weight": 800}, "italic": {"style": Pango.Style.ITALIC},
                     "underlined": {"underline": Pango.Underline.SINGLE},
                     "strikethrough": {"strikethrough": True},
                     "obfuscated": {"underline": Pango.Underline.ERROR, "background": "#5a3e8a"}}[s]
            self.buf.create_tag(s, **props)
        for name, _c, hexc, _l in S.COLORS:
            self.buf.create_tag("c:" + name, foreground=hexc)
        self._load_runs(self.tpl.get("runs", []))
        self.buf.connect_after("insert-text", self._on_insert)
        self.buf.connect("mark-set", self._on_mark)
        box.append(self.view)
        note = Gtk.Label(xalign=0, wrap=True, label=(
            "Placeholders like {time} are filled in when the message is sent. "
            "Bedrock can't show underlined or crossed-out text, so that text looks normal there. "
            "Purple marks scrambled (obfuscated) text, which changes all the time in the game."))
        note.add_css_class("dim-label")
        note.add_css_class("caption")
        box.append(note)
        g2.add(box)
        page.add(g2)

        g3 = Adw.PreferencesGroup()
        test = Adw.ActionRow(title="Try it out",
                             subtitle="Sends this message to everyone on the selected server now.")
        tb = Gtk.Button(label="Send Test", valign=Gtk.Align.CENTER)
        tb.connect("clicked", lambda *_: self._test())
        test.add_suffix(tb)
        g3.add(test)
        page.add(g3)
        tv.set_content(page)
        self.set_child(tv)

    # ---- toolbar -----------------------------------------------------------
    def _toolbar(self):
        """The formatting buttons: styles, colour picker, placeholder menu and clear formatting."""
        bar = Gtk.Box(spacing=4)
        self.style_btns = {}
        linked = Gtk.Box()
        linked.add_css_class("linked")
        for s, icon, tip in (("bold", "format-text-bold-symbolic", "Bold"),
                             ("italic", "format-text-italic-symbolic", "Italic"),
                             ("underlined", "format-text-underline-symbolic", "Underlined (Java only)"),
                             ("strikethrough", "format-text-strikethrough-symbolic", "Crossed out (Java only)")):
            b = Gtk.ToggleButton(icon_name=icon, tooltip_text=tip)
            b.connect("toggled", self._on_style, s)
            linked.append(b)
            self.style_btns[s] = b
        ob = Gtk.ToggleButton(label="?!", tooltip_text="Scrambled (obfuscated): letters that keep changing")
        ob.connect("toggled", self._on_style, "obfuscated")
        linked.append(ob)
        self.style_btns["obfuscated"] = ob
        bar.append(linked)

        self.color_chip = Gtk.Box(valign=Gtk.Align.CENTER)
        self.color_chip.add_css_class("mc-chip")
        cbox = Gtk.Box(spacing=6)
        cbox.append(self.color_chip)
        cbox.append(Gtk.Label(label="Colour"))
        self.color_btn = Gtk.MenuButton(child=cbox, tooltip_text="Text colour")
        pop = Gtk.Popover()
        grid = Gtk.Grid(row_spacing=6, column_spacing=6, margin_top=6, margin_bottom=6,
                        margin_start=6, margin_end=6)
        for i, (name, _c, _h, label) in enumerate(S.COLORS):
            sw = Gtk.Box()
            sw.add_css_class("mc-swatch")
            sw.add_css_class("mc-c-" + name)
            b = Gtk.Button(child=sw, tooltip_text=label)
            b.add_css_class("flat")
            b.connect("clicked", lambda _b, n=name: (pop.popdown(), self._set_color(n)))
            grid.attach(b, i % 8, i // 8, 1, 1)
        plain_b = Gtk.Button(label="No colour (white)")
        plain_b.add_css_class("flat")
        plain_b.connect("clicked", lambda *_: (pop.popdown(), self._set_color(None)))
        grid.attach(plain_b, 0, 2, 8, 1)
        pop.set_child(grid)
        self.color_btn.set_popover(pop)
        bar.append(self.color_btn)

        ins = Gtk.MenuButton(label="Insert", tooltip_text="Insert a placeholder")
        ipop = Gtk.Popover()
        ibox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        for ph, desc in S.PLACEHOLDERS:
            b = Gtk.Button()
            row = Gtk.Box(spacing=12)
            lbl = Gtk.Label(label=ph, xalign=0, width_chars=10)
            lbl.add_css_class("monospace")
            row.append(lbl)
            d = Gtk.Label(label=desc, xalign=0)
            d.add_css_class("dim-label")
            row.append(d)
            b.set_child(row)
            b.add_css_class("flat")
            b.connect("clicked", lambda _b, p=ph: (ipop.popdown(), self.buf.insert_at_cursor(p),
                                                   self.view.grab_focus()))
            ibox.append(b)
        ipop.set_child(ibox)
        ins.set_popover(ipop)
        bar.append(ins)

        clear = Gtk.Button(icon_name="edit-clear-all-symbolic",
                           tooltip_text="Remove colours and styles (from the selection, or everything)")
        clear.connect("clicked", lambda *_: self._clear())
        bar.append(clear)
        self._show_cur()
        return bar

    # ---- text and tags -------------------------------------------------------
    def _tags_for(self, style):
        """The text tag names for a style dict."""
        names = [s for s in S.STYLES if style.get(s)]
        if style.get("color"):
            names.append("c:" + style["color"])
        return names

    def _all_tags(self):
        """Every formatting tag name."""
        return list(S.STYLES) + ["c:" + c[0] for c in S.COLORS]

    def _load_runs(self, runs):
        """Put a template's text into the editor with its formatting."""
        self._busy = True
        self.buf.set_text("")
        for r in runs:
            self.buf.insert_with_tags_by_name(self.buf.get_end_iter(), r.get("text", ""), *self._tags_for(r))
        self._busy = False

    def runs(self):
        """The editor's text as message parts: neighbouring letters with the same formatting are
        joined.
        """
        out = []
        it = self.buf.get_start_iter()
        while not it.is_end():
            names = {t.props.name for t in it.get_tags()}
            style = {s: True for s in S.STYLES if s in names}
            col = next((n[2:] for n in names if n.startswith("c:")), None)
            if col:
                style["color"] = col
            ch = it.get_char()
            if out and {k: v for k, v in out[-1].items() if k != "text"} == style:
                out[-1]["text"] += ch
            else:
                out.append(dict(style, text=ch))
            it.forward_char()
        for r in out:
            r["text"] = S.clean_text(r["text"])
        return [r for r in out if r["text"]]

    def _on_insert(self, buf, end, text, _length):
        """Typed or pasted text gets the current style (self.cur), replacing whatever it had."""
        if self._busy:
            return
        start = end.copy()
        start.backward_chars(len(text))
        for n in self._all_tags():
            buf.remove_tag_by_name(n, start, end)
        for n in self._tags_for(self.cur):
            buf.apply_tag_by_name(n, start, end)

    def _on_mark(self, buf, it, mark):
        """The cursor moved: take on the style of the text just before it and show it on the
        buttons.
        """
        if self._busy or mark not in (buf.get_insert(), buf.get_selection_bound()) or buf.get_has_selection():
            return
        # pick up the style of the text just before the cursor, like a word processor
        prev = buf.get_iter_at_mark(buf.get_insert())
        if prev.backward_char():
            names = {t.props.name for t in prev.get_tags()}
            self.cur = {s: s in names for s in S.STYLES}
            self.cur["color"] = next((n[2:] for n in names if n.startswith("c:")), None)
            self._show_cur()

    def _show_cur(self):
        """Show the current style on the toolbar (without the buttons' own handlers reacting)."""
        self._busy = True
        for s, b in self.style_btns.items():
            b.set_active(bool(self.cur.get(s)))
        for c in S.COLORS:
            self.color_chip.remove_css_class("mc-c-" + c[0])
        self.color_chip.add_css_class("mc-c-" + (self.cur.get("color") or "white"))
        self._busy = False

    def _selection(self):
        """(start, end) of the selected text, or None."""
        b = self.buf.get_selection_bounds()
        return (b[0], b[1]) if b else None

    def _on_style(self, btn, style):
        """A style button was clicked: apply it to the selection, and to what's typed next."""
        if self._busy:
            return
        on = btn.get_active()
        self.cur[style] = on
        sel = self._selection()
        if sel:
            (self.buf.apply_tag_by_name if on else self.buf.remove_tag_by_name)(style, *sel)
        self.view.grab_focus()

    def _set_color(self, name):
        """Use a colour (None = no colour) for the selection and for what's typed next."""
        self.cur["color"] = name
        sel = self._selection()
        if sel:
            for c in S.COLORS:
                self.buf.remove_tag_by_name("c:" + c[0], *sel)
            if name:
                self.buf.apply_tag_by_name("c:" + name, *sel)
        self._show_cur()
        self.view.grab_focus()

    def _clear(self):
        """Remove all formatting from the selection, or from everything if nothing is selected."""
        sel = self._selection() or (self.buf.get_start_iter(), self.buf.get_end_iter())
        for n in self._all_tags():
            self.buf.remove_tag_by_name(n, *sel)
        self.cur = {"color": None, **{s: False for s in S.STYLES}}
        self._show_cur()

    # ---- actions ---------------------------------------------------------------
    def _current(self):
        """The template as it is in the editor right now."""
        return dict(self.tpl, name=self.name_row.get_text().strip(), runs=self.runs(),
                    show=S.SHOW[self.show_row.get_selected()][0])

    def _test(self):
        """Send the message as it is now to everyone on the selected server."""
        c = self.win.ctrl
        if not c or c.state != State.RUNNING:
            return self.win.toast("Start the server first, then send a test.")
        t = self._current()
        if not t["runs"]:
            return self.win.toast("Type a message first.")
        if not c.players:
            self.win.toast("Nobody is online, so nobody will see it. The server's reply is in the console.")
        self.win.scheduler.send(c, t, left=300, force=True)

    def _save(self):
        """Check the template has a name and text, hand it to on_save, and close."""
        t = self._current()
        if not t["name"]:
            return self.win.toast("Give the template a name.")
        if not t["runs"]:
            return self.win.toast("The message is empty.")
        self.on_save(t)
        self.close()


# --------------------------------------------------------------------------
# Repeating message settings
# --------------------------------------------------------------------------

class MessageDialog(Adw.Dialog):
    """The dialog for adding or changing a repeating message."""
    def __init__(self, view, msg, is_new):
        """view: the ScheduleView. msg: the message entry to edit (a new, empty one when is_new)."""
        super().__init__(title="Repeating Message", content_width=460)
        self.view, self.msg = view, msg
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.close())
        hb.pack_start(cancel)
        ok = Gtk.Button(label="Add" if is_new else "Save")
        ok.add_css_class("suggested-action")
        ok.connect("clicked", lambda *_: self._save(is_new))
        hb.pack_end(ok)
        tv.add_top_bar(hb)
        page = Adw.PreferencesPage()
        g = Adw.PreferencesGroup()
        self.tpl_row, self.tpl_ids = view.template_combo("Message", msg.get("template"))
        g.add(self.tpl_row)
        self.every = Adw.SpinRow.new_with_range(1, 999, 1)
        self.every.set_title("Send it every")
        self.every.set_value(int(msg.get("every", 30)))
        g.add(self.every)
        self.unit = Adw.ComboRow(title="Unit", model=Gtk.StringList.new([u[0] for u in S.UNITS]))
        self.unit.set_selected([u[0] for u in S.UNITS].index(msg.get("unit", "minutes")))
        g.add(self.unit)
        self.only = Adw.SwitchRow(title="Only when players are online",
                                  subtitle="Skip it when nobody's there to read it",
                                  active=msg.get("only_players", True))
        g.add(self.only)
        page.add(g)
        if not is_new:
            g2 = Adw.PreferencesGroup()
            d = Gtk.Button(label="Remove This Repeating Message", halign=Gtk.Align.CENTER)
            d.add_css_class("destructive-action")
            d.connect("clicked", lambda *_: (view.remove_message(msg), self.close()))
            g2.add(d)
            page.add(g2)
        tv.set_content(page)
        self.set_child(tv)

    def _save(self, is_new):
        """Store the choices. A new or changed interval starts counting from now."""
        if not self.tpl_ids:
            return self.view.win.toast("Make a message template first.")
        new_every = (int(self.every.get_value()), S.UNITS[self.unit.get_selected()][0])
        if (new_every != (self.msg.get("every"), self.msg.get("unit"))) or is_new:
            self.msg["last"] = time.time()     # count the new interval from now
        self.msg.update(template=self.tpl_ids[self.tpl_row.get_selected()], every=new_every[0],
                        unit=new_every[1], only_players=self.only.get_active())
        self.msg.setdefault("enabled", True)
        self.msg.setdefault("id", S.new_id())
        self.view.save_message(self.msg, is_new)
        self.close()


# Who a join message is shown to: (stored value, text shown).
JOIN_TO = [("player", "The player who joined"), ("everyone", "Everyone on the server")]


class JoinDialog(Adw.Dialog):
    """The dialog for adding or changing a message shown when a player joins."""
    def __init__(self, view, msg, is_new):
        """view: the ScheduleView. msg: the join entry to edit (a new, empty one when is_new)."""
        super().__init__(title="Join Message", content_width=460)
        self.view, self.msg = view, msg
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar(show_end_title_buttons=False, show_start_title_buttons=False)
        cancel = Gtk.Button(label="Cancel")
        cancel.connect("clicked", lambda *_: self.close())
        hb.pack_start(cancel)
        ok = Gtk.Button(label="Add" if is_new else "Save")
        ok.add_css_class("suggested-action")
        ok.connect("clicked", lambda *_: self._save(is_new))
        hb.pack_end(ok)
        tv.add_top_bar(hb)
        page = Adw.PreferencesPage()
        g = Adw.PreferencesGroup(description="{player} in the message becomes the name of the player who joined.")
        self.tpl_row, self.tpl_ids = view.template_combo("Message", msg.get("template"))
        g.add(self.tpl_row)
        self.to = Adw.ComboRow(title="Show it to", model=Gtk.StringList.new([t[1] for t in JOIN_TO]))
        self.to.set_selected([t[0] for t in JOIN_TO].index(msg.get("to", "player")))
        g.add(self.to)
        self.delay = Adw.SpinRow.new_with_range(0, 120, 1)
        self.delay.set_title("Wait before showing it")
        self.delay.set_subtitle("Seconds. A short wait lets the world finish loading for them.")
        self.delay.set_value(float(msg.get("delay", 3)))
        g.add(self.delay)
        self.first = Adw.SwitchRow(title="Only the first time they join",
                                   subtitle="For welcoming new players", active=msg.get("first_only", False))
        g.add(self.first)
        page.add(g)
        if not is_new:
            g2 = Adw.PreferencesGroup()
            d = Gtk.Button(label="Remove This Join Message", halign=Gtk.Align.CENTER)
            d.add_css_class("destructive-action")
            d.connect("clicked", lambda *_: (view.remove_join(msg), self.close()))
            g2.add(d)
            page.add(g2)
        tv.set_content(page)
        self.set_child(tv)

    def _save(self, is_new):
        """Store the choices and refresh the tab."""
        if not self.tpl_ids:
            return self.view.win.toast("Make a message template first.")
        self.msg.update(template=self.tpl_ids[self.tpl_row.get_selected()], to=JOIN_TO[self.to.get_selected()][0],
                        delay=int(self.delay.get_value()), first_only=self.first.get_active())
        self.msg.setdefault("enabled", True)
        self.msg.setdefault("id", S.new_id())
        self.view.save_join(self.msg, is_new)
        self.close()


# --------------------------------------------------------------------------
# The tab
# --------------------------------------------------------------------------

class ScheduleView(Gtk.Box):
    """The Schedule tab for the selected server.

    It is rebuilt from the settings whenever something is added, removed or the server changes
    (rebuild), and its time texts ("next in 12 min") are updated every second (refresh).
    """
    def __init__(self, win):
        """win: the main window (gives the settings, the scheduler and toasts)."""
        super().__init__(orientation=Gtk.Orientation.VERTICAL)
        _install_css()
        self.win = win
        self.ctrl = None
        self.page = None
        self._live = []      # (row, fn) whose subtitles change over time

    @property
    def templates(self):
        """The shared template list."""
        return self.win.cfg.data["templates"]

    def _save(self, *parts):
        """Send changed parts of the settings to the background service, which checks and saves
        them: "messages", "join", "restart", "backup" (this server's schedule), "templates"
        (shared by all servers), "backup_keep" or "backup_dir". If the service refuses, the tab
        goes back to the saved settings."""
        c = self.ctrl
        try:
            for part in parts:
                if part == "templates":
                    self.win.client.call_sync("templates.set", {"templates": self.templates})
                elif part in ("backup_keep", "backup_dir"):
                    c.call_sync("server.cfg.set", {"key": part, "value": c.cfg.get(part, 10 if part == "backup_keep" else "")})
                else:
                    c.call_sync("schedule.set", {"part": part, "value": S.plan(c.cfg)[part]})
        except client.ServiceError as e:
            self.win.toast(f"Not saved: {e}")
            self.win.resync(c)
            GLib.idle_add(lambda: (self.rebuild(), False)[1])

    def load(self, ctrl):
        """Show the schedule of this server (None when there are no servers)."""
        self.ctrl = ctrl
        self.rebuild()

    def rebuild(self):
        """Build the whole page again from the current settings."""
        if self.page is not None:
            self.remove(self.page)
        self.page = Adw.PreferencesPage(vexpand=True)
        self._live = []
        self.append(self.page)
        if not self.ctrl:
            return
        self.plan = S.plan(self.ctrl.cfg)
        self._build_messages()
        self._build_join()
        self._build_templates()
        self._build_restart()
        self._build_backup()
        g = Adw.PreferencesGroup()
        note = Gtk.Label(wrap=True, xalign=0, label=(
            "Schedules only run while this app is open. To keep them going without the window, "
            "turn on Run in Background (System Tray) in the ☰ menu."))
        note.add_css_class("dim-label")
        note.add_css_class("caption")
        g.add(note)
        self.page.add(g)
        self.refresh()

    def refresh(self):
        """Update the times shown (called every second)."""
        for row, fn in self._live:
            row.set_subtitle(fn())

    # ---- helpers -----------------------------------------------------------
    def template_combo(self, title, selected_id, subtitle=None):
        """A drop-down of the templates with selected_id chosen. Returns (row, list of ids in
        order).
        """
        ids = [t["id"] for t in self.templates]
        row = Adw.ComboRow(title=title, model=Gtk.StringList.new([t["name"] for t in self.templates]))
        if subtitle:
            row.set_subtitle(subtitle)
        if selected_id in ids:
            row.set_selected(ids.index(selected_id))
        return row, ids

    def _template(self, tid):
        """The template with this id, or None."""
        return next((t for t in self.templates if t["id"] == tid), None)

    def _icon_button(self, icon, tip, cb):
        """A small flat icon button for the end of a row."""
        b = Gtk.Button(icon_name=icon, tooltip_text=tip, valign=Gtk.Align.CENTER)
        b.add_css_class("flat")
        b.connect("clicked", lambda *_: cb())
        return b

    # ---- repeating messages ------------------------------------------------
    def _build_messages(self):
        """The "Repeating messages" section."""
        add = Gtk.Button(valign=Gtk.Align.CENTER, child=Adw.ButtonContent(icon_name="list-add-symbolic",
                                                                         label="Add"))
        add.add_css_class("flat")
        add.connect("clicked", lambda *_: MessageDialog(self, {"every": 30, "unit": "minutes"}, True)
                    .present(self.win))
        g = Adw.PreferencesGroup(title="Repeating messages", header_suffix=add,
                                 description="Sent to everyone on this server again and again.")
        msgs = self.plan["messages"]
        if not msgs:
            r = Adw.ActionRow(title="No repeating messages yet",
                              subtitle="Click Add to send a message every few minutes, hours or days.")
            r.add_css_class("dim-label")
            g.add(r)
        for m in msgs:
            t = self._template(m.get("template"))
            row = Adw.ActionRow(title=t["name"] if t else "(template removed)", title_lines=1)
            row.set_subtitle_lines(2)

            def sub(m=m):
                """The row's subtitle: how often, conditions and when it's next due."""
                bits = [S.describe_every(m)]
                if m.get("only_players", True):
                    bits.append("only when players are online")
                if m.get("enabled", True) and m.get("last") is not None:
                    due = m["last"] + S.every_seconds(m)
                    running = self.ctrl.state == State.RUNNING
                    bits.append(f"next {_when(max(due, time.time()))}" if running else "waits for the server")
                elif not m.get("enabled", True):
                    bits.append("paused")
                return " · ".join(bits)
            self._live.append((row, sub))
            sw = Gtk.Switch(active=m.get("enabled", True), valign=Gtk.Align.CENTER,
                            tooltip_text="On or off")
            sw.connect("notify::active", lambda s, _p, m=m: self._toggle_message(m, s.get_active()))
            row.add_suffix(self._icon_button("mail-send-symbolic", "Send it now",
                                             lambda m=m: self._send_now(m)))
            row.add_suffix(self._icon_button("document-edit-symbolic", "Change",
                                             lambda m=m: MessageDialog(self, m, False).present(self.win)))
            row.add_suffix(sw)
            g.add(row)
        self.page.add(g)

    def _toggle_message(self, m, on):
        """Switch a repeating message on or off (switching on starts the wait again)."""
        m["enabled"] = on
        if on:
            m["last"] = time.time()
        self._save("messages")
        self.refresh()

    def _send_now(self, m):
        """Send a repeating message right away (and count the next one from now)."""
        c = self.ctrl
        if c.state != State.RUNNING:
            return self.win.toast("The server isn't running.")
        try:
            sent = c.call_sync("schedule.send_message", {"id": m.get("id")})
        except client.ServiceError as e:
            return self.win.toast(str(e))
        if sent:
            self.win.toast("Sent.")
        else:
            self.win.toast("Not sent: nobody is online." if not c.players else "Couldn't send it.")

    def save_message(self, m, is_new):
        """Store a new or changed repeating message."""
        if is_new:
            self.plan["messages"].append(m)
        self._save("messages")
        self.rebuild()

    def remove_message(self, m):
        """Delete a repeating message."""
        self.plan["messages"].remove(m)
        self._save("messages")
        self.rebuild()

    # ---- join messages -----------------------------------------------------
    def _build_join(self):
        """The "When a player joins" section."""
        add = Gtk.Button(valign=Gtk.Align.CENTER, child=Adw.ButtonContent(icon_name="list-add-symbolic",
                                                                         label="Add"))
        add.add_css_class("flat")
        add.connect("clicked", lambda *_: JoinDialog(self, {"to": "player", "delay": 3}, True).present(self.win))
        g = Adw.PreferencesGroup(title="When a player joins", header_suffix=add,
                                 description="Greet players as they arrive. Use {player} for their name.")
        joins = self.plan["join"]
        if not joins:
            r = Adw.ActionRow(title="No join messages yet",
                              subtitle="Click Add to welcome players or show them the rules.")
            r.add_css_class("dim-label")
            g.add(r)
        for m in joins:
            t = self._template(m.get("template"))
            row = Adw.ActionRow(title=t["name"] if t else "(template removed)", title_lines=1)
            bits = ["to the player who joined" if m.get("to", "player") == "player" else "to everyone"]
            d = int(m.get("delay", 3))
            bits.append(f"after {S.plural(d, 'second')}" if d else "straight away")
            if m.get("first_only"):
                bits.append("only their first time")
            if not m.get("enabled", True):
                bits.append("paused")
            row.set_subtitle("Shown " + " · ".join(bits))
            sw = Gtk.Switch(active=m.get("enabled", True), valign=Gtk.Align.CENTER, tooltip_text="On or off")
            sw.connect("notify::active", lambda s, _p, m=m: (m.__setitem__("enabled", s.get_active()),
                                                            self._save("join"), GLib.idle_add(self.rebuild)))
            row.add_suffix(self._icon_button("document-edit-symbolic", "Change",
                                             lambda m=m: JoinDialog(self, m, False).present(self.win)))
            row.add_suffix(sw)
            g.add(row)
        self.page.add(g)

    def save_join(self, m, is_new):
        """Store a new or changed join message."""
        if is_new:
            self.plan["join"].append(m)
        self._save("join")
        self.rebuild()

    def remove_join(self, m):
        """Delete a join message."""
        self.plan["join"].remove(m)
        self._save("join")
        self.rebuild()

    # ---- templates ---------------------------------------------------------
    def _build_templates(self):
        """The "Message templates" section, with a coloured preview of each template."""
        add = Gtk.Button(valign=Gtk.Align.CENTER, child=Adw.ButtonContent(icon_name="list-add-symbolic",
                                                                         label="New"))
        add.add_css_class("flat")
        add.connect("clicked", lambda *_: self._edit_template(None))
        g = Adw.PreferencesGroup(title="Message templates", header_suffix=add,
                                 description="Shared by all your servers. Use them for repeating messages, "
                                             "join messages and restart warnings.")
        for t in self.templates:
            show = dict(S.SHOW).get(t.get("show", "chat"), "")
            row = Adw.ActionRow(use_markup=True)   # the preview shows the colours and styles
            row.set_subtitle(S.markup(t.get("runs", []), 140))
            row.set_subtitle_lines(2)
            row.set_title(GLib.markup_escape_text(t["name"]) + f'  <span size="small" alpha="60%">{show}</span>')
            row.add_suffix(self._icon_button("document-edit-symbolic", "Edit", lambda t=t: self._edit_template(t)))
            row.add_suffix(self._icon_button("edit-copy-symbolic", "Make a copy", lambda t=t: self._copy_template(t)))
            row.add_suffix(self._icon_button("user-trash-symbolic", "Delete", lambda t=t: self._delete_template(t)))
            g.add(row)
        self.page.add(g)

    def _edit_template(self, t):
        """Open the editor for a template, or for a new one when t is None."""
        is_new = t is None
        base = t or {"id": S.new_id(), "name": "", "show": "chat", "runs": []}

        def done(new):
            """Store the edited template in the list."""
            if is_new:
                self.templates.append(new)
            else:
                self.templates[self.templates.index(t)] = new
            self._save("templates")
            self.rebuild()
        TemplateEditor(self.win, base, done).present(self.win)

    def _copy_template(self, t):
        """Add a copy of a template right after it."""
        import copy
        c = copy.deepcopy(t)
        c.update(id=S.new_id(), name=t["name"] + " (copy)")
        self.templates.insert(self.templates.index(t) + 1, c)
        self._save("templates")
        self.rebuild()

    def _uses(self, tid):
        """Where a template is used, as descriptions like "Survival (join message)"."""
        out = []
        for s in self.win.cfg.servers:
            p = S.plan(s)
            if any(m.get("template") == tid for m in p["messages"]):
                out.append(f"{s['name']} (repeating message)")
            if any(m.get("template") == tid for m in p["join"]):
                out.append(f"{s['name']} (join message)")
            r = p["restart"]
            if r.get("warn_template") == tid or r.get("countdown_template") == tid:
                out.append(f"{s['name']} (restart messages)")
        return out

    def _delete_template(self, t):
        """Delete a template after asking, unless something still uses it."""
        uses = self._uses(t["id"])
        if uses:
            return _alert(self.win, "This template is in use",
                          "Choose a different template here first:\n• " + "\n• ".join(uses))

        def go():
            """The user agreed: delete it."""
            self.templates.remove(t)
            self._save("templates")
            self.rebuild()
        _alert(self.win, f"Delete “{t['name']}”?", "This can't be undone.", "Delete", go, destructive=True)

    # ---- scheduled restart -------------------------------------------------
    def _build_restart(self):
        """The "Scheduled restart" section. Every change is saved straight away."""
        r = self.plan["restart"]
        g = Adw.PreferencesGroup(title="Scheduled restart",
                                 description="Restarting now and then keeps a server running smoothly. "
                                             "Players get warned first.")
        en = Adw.SwitchRow(title="Restart on a schedule", active=r["enabled"])
        g.add(en)
        mode = Adw.ComboRow(title="When", model=Gtk.StringList.new(["Every few hours or days",
                                                                     "Every day at set times"]))
        mode.set_selected(0 if r["mode"] == "interval" else 1)
        g.add(mode)
        every = Adw.SpinRow.new_with_range(1, 999, 1)
        every.set_title("Every")
        every.set_value(int(r["every"]))
        unit = Adw.ComboRow(title="Unit", model=Gtk.StringList.new([u[0] for u in S.UNITS]))
        unit.set_selected([u[0] for u in S.UNITS].index(r.get("unit", "hours")))
        g.add(every)
        g.add(unit)
        times = Adw.EntryRow(title="At (24-hour clock, e.g. 04:00, 16:00)", text=", ".join(r["times"]),
                             show_apply_button=True)
        g.add(times)
        warn = Adw.EntryRow(title="Warn players this many minutes before (e.g. 15, 5, 1)",
                            text=", ".join(str(w) for w in r["warn"]), show_apply_button=True)
        g.add(warn)
        wt, wids = self.template_combo("Warning message", r.get("warn_template"),
                                       "{time} shows how long is left")
        g.add(wt)
        cd = Adw.SwitchRow(title="Count down the last 10 seconds in chat", active=r.get("countdown", True))
        g.add(cd)
        ct, cids = self.template_combo("Countdown message", r.get("countdown_template"),
                                       "{seconds} shows the number")
        g.add(ct)
        do = Adw.SwitchRow(title="Restart the server when the time is up", active=r.get("do_restart", True),
                           subtitle="Turn off to only send the warnings")
        g.add(do)

        nxt = Adw.ActionRow(title="Next restart")
        nxt.set_subtitle_lines(2)

        def next_text():
            """The "Next restart" row's subtitle."""
            sch = self.win.scheduler
            left = sch.countdown_left(self.ctrl)
            st = sch._st(self.ctrl)
            if st.manual and st.target:
                return f"Countdown running: {_when(st.target)}"
            if not r["enabled"]:
                return "Not scheduled"
            if self.ctrl.state != State.RUNNING:
                return "Worked out once the server is running"
            ts = st.target or sch.next_restart(self.ctrl)
            text = _when(ts) or "Not scheduled"
            if not r.get("do_restart", True):
                text += " · warnings only"
            return text + (" · warning players now" if left else "")
        self._live.append((nxt, next_text))
        cancel = Gtk.Button(label="Skip", valign=Gtk.Align.CENTER,
                            tooltip_text="Skip the next restart (if players were warned, they're told)")

        def skip(*_):
            """Skip the next restart (players are told only if they were already warned)."""
            st = self.win.scheduler._st(self.ctrl)
            if st.target is None:
                return self.win.toast("There's no restart coming up to skip.")
            warned = bool(st.warned) or st.manual
            self.win.scheduler.cancel(self.ctrl, tell_players=warned)
            self.win.toast("Skipped. The next one is " + (_when(self.win.scheduler.next_restart(self.ctrl))
                                                          or "not scheduled") + ".")
            self.refresh()
        cancel.connect("clicked", skip)
        nxt.add_suffix(cancel)
        now_btn = Gtk.MenuButton(label="Restart with Countdown…", valign=Gtk.Align.CENTER)
        pop = Gtk.Popover()
        pbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin_top=8, margin_bottom=8,
                       margin_start=8, margin_end=8)
        pbox.append(Gtk.Label(label="Restart in how many minutes?", xalign=0))
        spin = Gtk.SpinButton.new_with_range(1, 120, 1)
        spin.set_value(max(r["warn"] or [5]))
        pbox.append(spin)
        go = Gtk.Button(label="Start Countdown")
        go.add_css_class("suggested-action")
        pbox.append(go)
        pop.set_child(pbox)
        now_btn.set_popover(pop)

        def start_cd(*_):
            """Start a restart countdown now with the chosen number of minutes."""
            pop.popdown()
            if self.ctrl.state != State.RUNNING:
                return self.win.toast("The server isn't running.")
            self.win.scheduler.start_countdown(self.ctrl, int(spin.get_value()))
            self.refresh()
        go.connect("clicked", start_cd)
        nxt.add_suffix(now_btn)
        g.add(nxt)

        def show_mode():
            """Show the rows that belong to the chosen kind of schedule."""
            interval = mode.get_selected() == 0
            every.set_visible(interval)
            unit.set_visible(interval)
            times.set_visible(not interval)
            ct.set_sensitive(cd.get_active())
        show_mode()

        def changed(*_):
            """Save the switches and drop-downs (the shortest allowed interval is 10 minutes)."""
            r.update(enabled=en.get_active(), mode="interval" if mode.get_selected() == 0 else "daily",
                     every=int(every.get_value()), unit=S.UNITS[unit.get_selected()][0],
                     countdown=cd.get_active(), do_restart=do.get_active())
            if wids:
                r["warn_template"] = wids[wt.get_selected()]
            if cids:
                r["countdown_template"] = cids[ct.get_selected()]
            if r["mode"] == "interval" and S.every_seconds(r) < 600:
                r["every"], r["unit"] = 10, "minutes"
                every.set_value(10)
                unit.set_selected(0)
                self.win.toast("The shortest restart schedule is every 10 minutes.")
            show_mode()
            self._save("restart")
            self.refresh()
        for w, sig in ((en, "notify::active"), (mode, "notify::selected"), (every, "notify::value"),
                       (unit, "notify::selected"), (wt, "notify::selected"), (cd, "notify::active"),
                       (ct, "notify::selected"), (do, "notify::active")):
            w.connect(sig, changed)

        def apply_times(row):
            """Check and save the daily restart times."""
            try:
                ts = S.parse_times(row.get_text())
            except ValueError as e:
                row.add_css_class("error")
                return self.win.toast(f"“{e}” isn't a time. Use the 24-hour clock, like 04:00 or 16:30.")
            if not ts:
                row.add_css_class("error")
                return self.win.toast("Enter at least one time.")
            row.remove_css_class("error")
            r["times"] = ts
            row.set_text(", ".join(ts))
            self._save("restart")
            self.refresh()
        times.connect("apply", apply_times)

        def apply_warn(row):
            """Check and save the warning minutes."""
            try:
                ws = S.parse_minutes(row.get_text())
            except ValueError as e:
                row.add_css_class("error")
                return self.win.toast(f"“{e}” isn't a number of minutes.")
            row.remove_css_class("error")
            r["warn"] = ws
            row.set_text(", ".join(str(w) for w in ws))
            self._save("restart")
            self.refresh()
        warn.connect("apply", apply_warn)
        self.page.add(g)

    # ---- backups -------------------------------------------------------------
    def _build_backup(self):
        """The "Backup when restarting" section: what to back up, where, and how many to keep."""
        cfg = self.ctrl.cfg
        b = self.plan["backup"]
        g = Adw.PreferencesGroup(title="Backup when restarting",
                                 description="Made by scheduled restarts and countdowns, after the server has "
                                             "stopped. The server starts again once the backup is saved and "
                                             "checked (or right away if the backup fails, with a warning). "
                                             "Also made when play time ends, if that's turned on in the Play "
                                             "Time tab.")
        world = Adw.SwitchRow(title="Back up the world", active=b["world"])
        conf = Adw.SwitchRow(title="Back up the server settings", active=b["config"],
                             subtitle="server.properties, operators, " +
                                      ("whitelist, bans" if cfg["type"] == "java" else "allowlist, permissions") +
                                      ", and this app's settings for the server")
        for w in (world, conf):
            w.connect("notify::active", lambda *_: (b.update(world=world.get_active(), config=conf.get_active()),
                                                    self._save("backup")))
            g.add(w)

        folder = Adw.ActionRow(title="Backup folder", subtitle=S.backup_dir(cfg))
        folder.set_subtitle_selectable(True)
        folder.add_suffix(self._icon_button("folder-open-symbolic", "Open the folder",
                                            lambda: self.win.open_backups()))
        folder.add_suffix(self._icon_button("document-edit-symbolic", "Choose a different folder",
                                            lambda: self._choose_folder(folder)))
        if cfg.get("backup_dir"):
            folder.add_suffix(self._icon_button("edit-undo-symbolic", "Back to the server's own backups folder",
                                                lambda: self._set_folder("", folder)))
        g.add(folder)
        keep = Adw.SpinRow.new_with_range(0, 1000, 1)
        keep.set_title("Automatic backups to keep")
        keep.set_subtitle("Older automatic backups are deleted. 0 keeps them all. Manual backups are never deleted.")
        keep.set_value(int(cfg.get("backup_keep", 10)))
        keep.connect("notify::value", lambda *_: (cfg.__setitem__("backup_keep", int(keep.get_value())),
                                                  self._save("backup_keep")))
        g.add(keep)
        now = Adw.ActionRow(title="Back up now", subtitle="Saves the world and settings while the server is stopped.")
        nb = Gtk.Button(label="Back Up", valign=Gtk.Align.CENTER)
        nb.connect("clicked", lambda *_: self.win.backup_world())
        now.add_suffix(nb)
        g.add(now)
        rs = Adw.ActionRow(title="Restore a backup", subtitle="Choose one of this server's backups and put it back.")
        rb = Gtk.Button(label="Restore…", valign=Gtk.Align.CENTER)
        rb.connect("clicked", lambda *_: self.win.open_restore())
        rs.add_suffix(rb)
        g.add(rs)
        self.page.add(g)

    def _choose_folder(self, row):
        """Let the user pick a different backup folder."""
        dlg = Gtk.FileDialog(title="Choose a backup folder")
        try:
            dlg.set_initial_folder(Gio.File.new_for_path(S.backup_dir(self.ctrl.cfg)))
        except GLib.Error:
            pass

        def done(d, res):
            """The folder dialog closed: use the chosen folder (if any)."""
            try:
                f = d.select_folder_finish(res)
            except GLib.Error:
                return
            if f and f.get_path():
                self._set_folder(f.get_path(), row)
        dlg.select_folder(self.win, None, done)

    def _set_folder(self, path, row):
        """Use this backup folder ("" = the server's own backups folder)."""
        if path and not os.access(path, os.W_OK):
            return self.win.toast("That folder can't be written to.")
        self.ctrl.cfg["backup_dir"] = path
        self._save("backup_dir")
        self.rebuild()
