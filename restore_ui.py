"""The "Restore a Backup" dialog.

Page 1 lists one server's backups (newest first) with their date, time, size, how they were
made and what they contain; backups can be deleted there to free space. With several servers, a
drop-down at the top chooses whose backups are shown.

Choosing a backup opens page 2: the backup is read back in full first (schedule.inspect_backup),
so a damaged one is found before anything changes. Then the user picks what to restore (world,
settings), whether to back up the current server first (on by default), and sees how much disk
space it needs. A last confirmation says plainly what will be replaced and whether it can be
undone. The restore itself (schedule.restore_backup) runs like the other long jobs, with its
progress in the status card and console. A running server is stopped first and started again
afterwards.
"""

import os
import shutil
import time
from datetime import datetime

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk  # noqa: E402

import core  # noqa: E402
import schedule as S  # noqa: E402
from core import State  # noqa: E402

KIND_ICON = {"auto": "alarm-symbolic", "manual": "document-save-symbolic", "prerestore": "edit-undo-symbolic"}
MARGIN = 50 * 1048576   # spare room kept free on top of what a restore needs (as in schedule.py)


def when_text(when, seconds=False):
    """A backup's date and time, e.g. "Saturday 12 December 2026 at 18:40" (":05" more with
    seconds, to tell apart backups made in the same minute)."""
    return f"{when:%A} {when.day} {when:%B %Y} at {when:%H:%M}" + (f":{when:%S}" if seconds else "")


def ago_text(when, now=None):
    """How long ago, roughly: "just now", "5 minutes ago", "yesterday", "3 weeks ago"…"""
    sec = ((now or datetime.now()) - when).total_seconds()
    if sec < 90:
        return "just now"
    if sec < 3600:
        return f"{S.plural(round(sec / 60), 'minute')} ago"
    if sec < 86400:
        return f"{S.plural(round(sec / 3600), 'hour')} ago"
    days = int(sec // 86400)
    if days == 1:
        return "yesterday"
    if days < 14:
        return f"{days} days ago"
    if days < 60:
        return f"{days // 7} weeks ago"
    if days < 730:
        return f"{days // 30} months ago"
    return f"{days // 365} years ago"


def _ask(parent, heading, body, ok_label, on_ok, destructive=False):
    """Ask a yes/no question over the dialog and call on_ok() if the user agrees."""
    d = Adw.AlertDialog.new(heading, body)
    d.add_response("cancel", "Cancel")
    d.add_response("ok", ok_label)
    d.set_response_appearance(
        "ok", Adw.ResponseAppearance.DESTRUCTIVE if destructive else Adw.ResponseAppearance.SUGGESTED)
    d.set_default_response("cancel")
    d.set_close_response("cancel")
    d.connect("response", lambda _d, r: on_ok() if r == "ok" else None)
    d.present(parent)


def _free(path):
    """Free bytes on the drive holding path (or its nearest existing parent folder)."""
    while path and not os.path.exists(path):
        path = os.path.dirname(path)
    try:
        return shutil.disk_usage(path or "/").free
    except OSError:
        return 0


def _device(path):
    """The drive (st_dev) of path or its nearest existing parent folder."""
    while path and not os.path.exists(path):
        path = os.path.dirname(path)
    try:
        return os.stat(path or "/").st_dev
    except OSError:
        return None


class RestoreDialog(Adw.Dialog):
    """The dialog: a list of backups, and a page to check and restore one."""

    def __init__(self, win, ctrl):
        """win: the main window. ctrl: the server whose backups are shown first."""
        super().__init__(title="Restore a Backup", content_width=640, content_height=700)
        self.win = win
        self.ctrl = ctrl
        self._token = 0          # changes when the restore page is left, so late check results are ignored
        self.nav = Adw.NavigationView()
        self.set_child(self.nav)

        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        self.list_holder = Adw.Bin()
        tv.set_content(self.list_holder)
        self.nav.add(Adw.NavigationPage(title="Restore a Backup", tag="list", child=tv))
        self.nav.connect("popped", lambda *_: self._left_restore_page())
        self.rebuild()

    # ---- page 1: the list -----------------------------------------------------
    def rebuild(self):
        """Fill the list page for self.ctrl."""
        ctrl = self.ctrl
        page = Adw.PreferencesPage()
        servers = list(self.win.ctrls.values())
        if len(servers) > 1:
            g = Adw.PreferencesGroup()
            names = [f"{c.cfg['name']}  ({'Java' if c.is_java else 'Bedrock'})" for c in servers]
            row = Adw.ComboRow(title="Server", subtitle="Whose backups to show",
                               model=Gtk.StringList.new(names))
            row.set_selected(servers.index(ctrl))
            row.connect("notify::selected", lambda r, *_: self._pick_server(servers[r.get_selected()]))
            g.add(row)
            page.add(g)

        backups = S.list_backups(ctrl.cfg)
        folder = S.backup_dir(ctrl.cfg)
        if ctrl.is_active():
            note = Adw.PreferencesGroup()
            r = Adw.ActionRow(title="This server is running",
                              subtitle="Restoring stops it (players are told and disconnected), restores the "
                                       "backup and starts it again.")
            r.add_prefix(Gtk.Image(icon_name="dialog-information-symbolic"))
            note.add(r)
            page.add(note)

        g = Adw.PreferencesGroup(title=f"Backups of “{ctrl.cfg['name']}”")
        g.set_description(
            f"Newest first. {S.plural(len(backups), 'backup')} using "
            f"{core.fmt_bytes(sum(b['size'] for b in backups))}; {core.fmt_bytes(_free(folder))} free on that drive."
            if backups else None)
        ob = Gtk.Button(icon_name="folder-open-symbolic", tooltip_text="Open the backup folder",
                        valign=Gtk.Align.CENTER)
        ob.add_css_class("flat")
        ob.connect("clicked", lambda *_: self._open_folder())
        g.set_header_suffix(ob)
        if not backups:
            empty = Adw.StatusPage(icon_name="document-save-symbolic", title="No backups yet",
                                   description="Make one with Back Up in the Settings tab, or let scheduled "
                                               "restarts make them (Schedule tab).")
            empty.add_css_class("compact")
            page.add(g)
            page.add(self._wrap(empty))
        else:
            now = datetime.now()
            minutes = [b["when"].replace(second=0) for b in backups]
            for b, minute in zip(backups, minutes):
                g.add(self._backup_row(b, now, seconds=minutes.count(minute) > 1))
            page.add(g)
        self.list_holder.set_child(page)

    def _wrap(self, widget):
        """Put a plain widget in a group, so it can go on a preferences page."""
        g = Adw.PreferencesGroup()
        g.add(widget)
        return g

    def _backup_row(self, b, now, seconds=False):
        """A row for one backup: when, what, size, and Restore / Delete buttons."""
        row = Adw.ActionRow(title=when_text(b["when"], seconds),
                            subtitle=f"{S.KIND_LABEL[b['kind']]} · {S.WHAT_LABEL[b['what']]} · "
                                     f"{core.fmt_bytes(b['size'])} · {ago_text(b['when'], now)}")
        row.set_tooltip_text(b["path"])
        row.add_prefix(Gtk.Image(icon_name=KIND_ICON[b["kind"]]))
        restore = Gtk.Button(label="Restore…", valign=Gtk.Align.CENTER)
        restore.connect("clicked", lambda *_: self._open_restore_page(b))
        delete = Gtk.Button(icon_name="user-trash-symbolic", tooltip_text="Delete this backup",
                            valign=Gtk.Align.CENTER)
        delete.add_css_class("flat")
        delete.connect("clicked", lambda *_: self._delete(b))
        row.add_suffix(restore)
        row.add_suffix(delete)
        row.set_activatable_widget(restore)
        return row

    def _pick_server(self, ctrl):
        """The server drop-down changed: show that server's backups."""
        if ctrl is not self.ctrl:
            self.ctrl = ctrl
            GLib.idle_add(lambda: (self.rebuild(), False)[1])   # not while the drop-down is still busy

    def _open_folder(self):
        """Open the backup folder in the file manager (creating it if needed)."""
        d = S.backup_dir(self.ctrl.cfg)
        os.makedirs(d, exist_ok=True)
        self.win.open_folder(d)

    def _delete(self, b):
        """Delete a backup for good, after asking."""
        def go():
            """The user agreed: delete it and refresh the list."""
            try:
                S.delete_backup(b["path"])
            except OSError as e:
                return self.win.toast(f"Could not delete the backup: {e}")
            self.ctrl.info(f"Deleted the backup {b['file']}.")
            self.win.toast(f"Backup deleted. {core.fmt_bytes(b['size'])} freed.")
            self.rebuild()
        _ask(self, "Delete this backup?",
                            f"The backup from {when_text(b['when'])} ({core.fmt_bytes(b['size'])}) is deleted "
                            "for good, which frees its space. This can't be undone.",
                            "Delete", go, destructive=True)

    # ---- page 2: check and restore ------------------------------------------
    def _left_restore_page(self):
        """Back to the list: forget the check that may still be running."""
        self._token += 1

    def _open_restore_page(self, b):
        """Show the restore page for a backup and start checking it."""
        self._token += 1
        token = self._token
        ctrl = self.ctrl
        self.backup = b
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        self.stack = Gtk.Stack(transition_type=Gtk.StackTransitionType.CROSSFADE)
        tv.set_content(self.stack)

        checking = Adw.StatusPage(icon_name="emblem-synchronizing-symbolic", title="Checking the backup…",
                                  description="Every file is read back to make sure the backup is complete and "
                                              "undamaged. Nothing on the server is changed yet.")
        self.check_bar = Gtk.ProgressBar(show_text=True, width_request=300, halign=Gtk.Align.CENTER)
        checking.set_child(self.check_bar)
        self.stack.add_named(checking, "checking")
        self.nav.push(Adw.NavigationPage(title=when_text(b["when"]), tag="restore", child=tv))

        last = [0.0]

        def progress(done, total):
            """Called from the checking thread: show how far it is, a few times a second."""
            now = time.monotonic()
            if now - last[0] > 0.2:
                last[0] = now
                core.ui(lambda: token == self._token and self.check_bar.set_fraction(done / max(total, 1)))

        def check():
            """In the background: check the backup, and measure the current world for the space sums."""
            scan = S.inspect_backup(b["path"], ctrl.cfg["type"], progress)
            wd = ctrl.world_dir()
            scan["current_world_bytes"] = core.folder_size(wd) if os.path.isdir(wd) else 0
            return scan

        def done(scan):
            """The backup is fine: show the choices."""
            if token == self._token:
                self._show_choices(ctrl, b, scan)

        def fail(e):
            """The backup can't be used: say why."""
            if token != self._token:
                return
            err = Adw.StatusPage(icon_name="dialog-error-symbolic", title="This backup can't be restored",
                                 description=f"{e}\n\nThe server hasn't been changed.")
            self.stack.add_named(err, "error")
            self.stack.set_visible_child_name("error")
        core.run_async(check, done, fail)

    def _show_choices(self, ctrl, b, scan):
        """The checked backup's page: what to restore, the safety copy, disk space, Restore."""
        page = Adw.PreferencesPage()
        if ctrl.is_active():
            g4 = Adw.PreferencesGroup()
            r = Adw.ActionRow(title="The server is running",
                              subtitle="It will be stopped (players are told and disconnected), restored, and "
                                       "started again.")
            r.add_prefix(Gtk.Image(icon_name="dialog-information-symbolic"))
            g4.add(r)
            page.add(g4)

        n_files = scan["world_files"] + len(scan["settings_files"])
        g = Adw.PreferencesGroup(
            title="What to restore",
            description=f"{S.KIND_LABEL[b['kind']]} · {S.WHAT_LABEL[b['what']]} · {core.fmt_bytes(b['size'])}. "
                        f"Checked: all {n_files} files are complete and undamaged.")
        has_world, has_settings = scan["world"] is not None, bool(scan["settings_files"])
        self.world_row = Adw.SwitchRow(title="Restore the world", active=has_world, visible=has_world)
        self.settings_row = Adw.SwitchRow(
            title="Restore the server settings", active=has_settings, visible=has_settings,
            subtitle="server.properties, operators, " +
                     ("whitelist and bans" if ctrl.is_java else "allowlist and permissions") +
                     ", as they were then. This app's own options for the server aren't changed.")
        g.add(self.world_row)
        g.add(self.settings_row)
        page.add(g)

        g2 = Adw.PreferencesGroup(title="Keep a copy of the server as it is now")
        self.safety_row = Adw.SwitchRow(title="Back up the current server first", active=True)
        g2.add(self.safety_row)
        page.add(g2)

        g3 = Adw.PreferencesGroup(title="Disk space")
        self.space_row = Adw.ActionRow(title="Space needed while restoring")
        self.space_icon = Gtk.Image()
        self.space_row.add_prefix(self.space_icon)
        g3.add(self.space_row)
        page.add(g3)

        self.restore_btn = Gtk.Button(label="Restore This Backup", halign=Gtk.Align.CENTER, margin_top=12)
        self.restore_btn.add_css_class("pill")
        self.restore_btn.add_css_class("destructive-action")
        self.restore_btn.connect("clicked", lambda *_: self._confirm(ctrl, b, scan))
        page.add(self._wrap_plain(self.restore_btn))

        for row in (self.world_row, self.settings_row, self.safety_row):
            row.connect("notify::active", lambda *_: self._update_choices(ctrl, scan))
        self._update_choices(ctrl, scan)
        self.stack.add_named(page, "ready")
        self.stack.set_visible_child_name("ready")

    def _wrap_plain(self, widget):
        """A group holding a widget without the boxed-list look (for the big button)."""
        g = Adw.PreferencesGroup()
        box = Gtk.Box(halign=Gtk.Align.CENTER)
        box.append(widget)
        g.add(box)
        return g

    def _where_world_goes(self, ctrl, scan):
        """The folder the restored world will go in (see schedule.restore_backup)."""
        if self.settings_row.get_active() and self.settings_row.get_visible():
            return os.path.join(ctrl.directory, scan["world"])
        return ctrl.world_dir()

    def _space(self, ctrl, scan):
        """(enough space?, explanation) for the current choices.

        Unpacking needs room for the restored files next to the server (the replaced world is
        deleted afterwards, so the folder doesn't grow). The copy of the current server needs up
        to the size of what it copies (worlds are already compressed, so gzip saves little).
        """
        world = self.world_row.get_active() and self.world_row.get_visible()
        settings = self.settings_row.get_active() and self.settings_row.get_visible()
        unpack = (scan["world_bytes"] if world else 0) + (scan["settings_bytes"] if settings else 0)
        copy = (scan["current_world_bytes"] if world else 0) + (64 * 1024 if settings else 0)
        copy = copy if self.safety_row.get_active() else 0
        root, bdir = ctrl.directory, S.backup_dir(ctrl.cfg)
        free_root = _free(root)
        if _device(root) == _device(bdir):
            ok = free_root >= unpack + copy + MARGIN
            text = (f"Up to {core.fmt_bytes(unpack + copy)}: {core.fmt_bytes(unpack)} to unpack the backup and up "
                    f"to {core.fmt_bytes(copy)} for the copy of the current server" if copy else
                    f"{core.fmt_bytes(unpack)} to unpack the backup") + f". {core.fmt_bytes(free_root)} is free."
        else:
            free_b = _free(bdir)
            ok = free_root >= unpack + MARGIN and (not copy or free_b >= copy + MARGIN)
            text = (f"{core.fmt_bytes(unpack)} to unpack the backup ({core.fmt_bytes(free_root)} free there)"
                    + (f", and up to {core.fmt_bytes(copy)} for the copy of the current server on the backup "
                       f"drive ({core.fmt_bytes(free_b)} free)" if copy else "") + ".")
        if ok:
            text += " The server folder doesn't grow: what's replaced is deleted once the backup is in place."
        else:
            text += " That's not enough. " + ("Turn off the copy, delete" if copy else "Delete") + \
                    " old backups in the list, or free up space."
        return ok, text

    def _update_choices(self, ctrl, scan):
        """Refresh the subtitles, the space check and the Restore button for the current choices."""
        world = self.world_row.get_active() and self.world_row.get_visible()
        settings = self.settings_row.get_active() and self.settings_row.get_visible()
        if self.world_row.get_visible():
            target = self._where_world_goes(ctrl, scan)
            name = os.path.basename(target)
            cur = scan["current_world_bytes"]
            self.world_row.set_subtitle(
                (f"Replaces the current world “{name}” ({core.fmt_bytes(cur)}) with the backup's "
                 f"({core.fmt_bytes(scan['world_bytes'])}). The current world is deleted."
                 if os.path.isdir(target) else
                 f"Puts the backup's world ({core.fmt_bytes(scan['world_bytes'])}) in “{name}”."))
        self.safety_row.set_subtitle(
            "Saved first as “Made before a restore” in the backup list, so you can undo this restore."
            if self.safety_row.get_active() else
            "Off: what's replaced is gone for good once the restore is done.")
        ok, text = self._space(ctrl, scan)
        self.space_row.set_subtitle(text)
        self.space_icon.set_from_icon_name("emblem-ok-symbolic" if ok else "dialog-warning-symbolic")
        for cls in ("success", "error"):
            self.space_icon.remove_css_class(cls)
        self.space_icon.add_css_class("success" if ok else "error")
        self.restore_btn.set_sensitive(ok and (world or settings))

    def _confirm(self, ctrl, b, scan):
        """The last question before restoring, saying exactly what happens."""
        world = self.world_row.get_active() and self.world_row.get_visible()
        settings = self.settings_row.get_active() and self.settings_row.get_visible()
        safety = self.safety_row.get_active()
        what = []
        if world:
            what.append(f"the world “{os.path.basename(self._where_world_goes(ctrl, scan))}”")
        if settings:
            what.append("the server settings")
        body = f"This replaces {' and '.join(what)} of “{ctrl.cfg['name']}” with the backup from {when_text(b['when'])}."
        if ctrl.is_active():
            body += "\n\nThe server is running: it will be stopped (players are disconnected) and started again."
        if safety:
            body += "\n\nA copy of the server as it is now is saved first, so you can undo this."
            label = "Restore"
        else:
            body += "\n\nYou chose not to keep a copy, so this can't be undone: what's replaced is gone for good."
            label = "Replace for Good"
        _ask(self, "Restore this backup?", body, label,
                            lambda: self._start(ctrl, b, scan, world, settings, safety), destructive=True)

    def _start(self, ctrl, b, scan, world, settings, safety):
        """Run the restore (stopping and restarting a running server around it) and close the dialog."""
        if ctrl.state == State.BUSY:
            return self.win.toast("Wait for the current task to finish.")
        if ctrl.state not in (State.STOPPED, State.RUNNING):
            return self.win.toast("Wait until the server has finished starting or stopping.")
        label = "Restoring backup"

        def job(progress):
            """In the background: the restore itself."""
            return S.restore_backup(ctrl, b["path"], scan, world, settings, safety, progress,
                                    say=lambda text: core.ui(ctrl.info, text))

        def finished(ok, res, start=None):
            """Report the result, refresh the window, and start the server again if it was running."""
            self.win.restored(ctrl, ok, res)
            if start:
                start()

        self.win.stack.set_visible_child_name("console")
        if ctrl.state == State.STOPPED:
            ctrl.run_busy(label, job, finished)
        else:
            self.win.scheduler.cancel(ctrl, tell_players=False)
            ctrl.send("say The server is restarting to restore a backup. Back in a moment!")

            def between(start):
                """Called once the server has stopped: restore, then start it again."""
                if not ctrl.run_busy(label, job, lambda ok, res: finished(ok, res, start)):
                    start()
            ctrl.restart(between=between)
        self.force_close()
