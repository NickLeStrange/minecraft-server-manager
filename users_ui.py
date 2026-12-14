# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""Portal users and the activity log, in the Remote Access dialog.

Anyone can look (the list comes from the service), but every change goes through the set-up
helper with pkexec, so the system password is asked each time: `mcsm-admin call` gets the change
as JSON on its standard input (passwords never appear on a command line) and passes it to the
service as root, which writes it to the activity log with the name of whoever typed the password.

A new user's authenticator app can be set up right here (scan the QR code, type the code it shows
to prove it worked), or left for them to do the first time they sign in to the portal.
"""

import json
import subprocess
import time

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, GLib, GObject, Gtk  # noqa: E402

import core  # noqa: E402
import qr  # noqa: E402
import totp  # noqa: E402
import users as U  # noqa: E402

HELPER = "/opt/mc-server-manager/mcsm-admin"
PKEXEC_CANCELLED = (126, 127)

# The order permissions are shown in, in groups
PERM_GROUPS = [
    ("Servers", ["power", "kill", "command", "update"]),
    ("Settings and content", ["settings", "packs", "schedule", "templates", "playtime", "kits"]),
    ("Backups", ["backup.create", "backup.restore", "backup.delete", "backup.settings"]),
    ("Setting up", ["create", "remove"]),
    ("Administration", ["audit", "users"]),
]
PERM_TITLES = {
    "power": "Start, stop and restart", "kill": "Force kill", "command": "Send console commands",
    "update": "Update the server software", "settings": "Change settings", "packs": "Manage packs and add-ons",
    "schedule": "Change messages and schedules", "templates": "Change message templates",
    "playtime": "Change play times", "kits": "Manage and give kits",
    "backup.create": "Make backups", "backup.restore": "Restore backups", "backup.delete": "Delete backups",
    "backup.settings": "Change backup settings", "create": "Set up new servers",
    "remove": "Remove servers from the list", "audit": "See the activity log", "users": "Manage portal users",
}
RISKY_COMMANDS = {"execute", "function", "schedule", "op", "deop", "reload", "stop"}

# How actions read in the activity log
ACTION_TEXT = {
    "server.create": "Set up a server", "server.remove": "Removed a server", "templates.set": "Changed the message templates",
    "server.start": "Started", "server.stop": "Stopped", "server.restart": "Restarted", "server.kill": "Force killed",
    "server.send": "Sent a command", "server.cfg.set": "Changed a setting", "server.props.save": "Changed server.properties",
    "server.update": "Updated the server software", "server.update_check": "Checked for a server update", "service.stop": "Stopped the background service",
    "server.check_start": "Started the server to check it after an update",
    "schedule.countdown": "Started a restart countdown", "kits.set": "Changed the kits",
    "kits.reset": "Let players claim a kit again", "kits.give": "Gave a kit", "packs.datapack.set": "Turned a data pack on or off",
    "packs.datapack.remove": "Removed a data pack", "packs.rp.active": "Chose the resource pack",
    "packs.rp.remove": "Removed a resource pack", "packs.remove_many": "Removed several packs",
    "packs.bedrock.set": "Turned an add-on on or off",
    "packs.bedrock.remove": "Removed an add-on", "packs.import": "Added packs",
    "backups.create": "Made a backup", "backups.delete": "Deleted a backup", "backups.restore": "Restored a backup",
    "schedule.set": "Changed a schedule", "schedule.send_message": "Sent a message", "schedule.countdown":
    "Started a restart countdown", "schedule.cancel": "Called off a restart", "schedule.test": "Tested a message",
    "users.create": "Added a portal user", "users.update": "Changed a portal user",
    "users.set_password": "Changed a user's password", "users.reset_totp": "Reset a user's authenticator app",
    "users.unlock": "Unlocked a user", "users.delete": "Removed a portal user",
    "login": "Signed in", "login.failed": "Failed to sign in", "logout": "Signed out",
}


def admin_call(call, params, done):
    """Make a change through the set-up helper (asks for the password). done(ok, value_or_error)
    runs on the main loop; a cancelled password dialog gives (False, None)."""
    def work():
        """In the background: run the helper with the request on its standard input."""
        p = subprocess.run(["pkexec", HELPER, "call"], input=json.dumps({"call": call, "params": params}),
                           capture_output=True, text=True, timeout=900, env=core.host_env())
        for line in p.stdout.splitlines():
            if line.startswith("RESULT: "):
                return True, json.loads(line[8:])
            if line.startswith("FAILED: "):
                return False, line[8:]
        if p.returncode in PKEXEC_CANCELLED:
            return False, None
        return False, (p.stdout + p.stderr).strip()[-300:] or f"The helper failed (exit code {p.returncode})."
    core.run_async(work, lambda r: done(*r), lambda e: done(False, str(e)))


def _when(t):
    """A time as text: "today 14:05", "yesterday 09:30" or "3 Mar 2026 18:00"."""
    if not t:
        return "never"
    lt = time.localtime(t)
    today = time.localtime()
    days = (time.mktime(today[:3] + (0, 0, 0) + today[6:]) - time.mktime(lt[:3] + (0, 0, 0) + lt[6:])) // 86400
    clock = time.strftime("%H:%M", lt)
    if days == 0:
        return f"today {clock}"
    if days == 1:
        return f"yesterday {clock}"
    return time.strftime("%-d %b %Y %H:%M", lt)


def perm_summary(u, server_names):
    """A short description of what a user may do."""
    perms = [p for p in u["perms"] if p != "view"]
    what = ", ".join(PERM_TITLES.get(p, p).lower() for p in perms) if perms else "look only"
    if u["servers"] is None:
        where = "all servers"
    else:
        names = [server_names.get(s, "a removed server") for s in u["servers"]]
        where = ", ".join(names) if names else "no servers"
    return f"{where[:1].upper()}{where[1:]}: {what}"


class QrCode(Gtk.Picture):
    """A QR code as a picture: black modules on a white square (scanners need the light border),
    drawn at a whole number of pixels per module so it stays sharp."""

    def __init__(self, text, scale=5):
        """text: what the code holds; scale: pixels per module."""
        rows = qr.encode(text)
        n = len(rows) + 8
        px = bytearray(b"\xff") * (n * scale) ** 2
        for r, row in enumerate(rows):
            for c, dark in enumerate(row):
                if dark:
                    for y in range((r + 4) * scale, (r + 5) * scale):
                        start = y * n * scale + (c + 4) * scale
                        px[start:start + scale] = bytes(scale)
        tex = Gdk.MemoryTexture.new(n * scale, n * scale, Gdk.MemoryFormat.G8, GLib.Bytes.new(bytes(px)), n * scale)
        super().__init__(paintable=tex, can_shrink=False, halign=Gtk.Align.CENTER)
        self.set_size_request(n * scale, n * scale)
        self.update_property([Gtk.AccessibleProperty.LABEL], ["QR code for the authenticator app"])


class TotpSetup(Adw.PreferencesGroup):
    """Set up an authenticator app: a QR code to scan, the key to type in by hand, and a box for
    the code the app then shows (checked here, so a mistyped set-up can't lock anyone out)."""

    def __init__(self, account):
        """account: the user name, shown in the app."""
        super().__init__(title="Authenticator app",
                         description="Scan this with an authenticator app (such as Google Authenticator, "
                                     "Microsoft Authenticator, Aegis or 2FAS) on the phone of the person who'll "
                                     "use this account, then type the 6-digit code it shows.")
        self.secret = totp.new_secret()
        self.qr_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, margin_top=12, margin_bottom=12)
        self.add(Gtk.ListBoxRow(child=self.qr_box, activatable=False, selectable=False))
        self.key = Adw.ActionRow(title="Or type this key into the app", subtitle_selectable=True)
        self.key.add_css_class("property")
        self.add(self.key)
        self.code = Adw.EntryRow(title="Code from the app", input_purpose=Gtk.InputPurpose.DIGITS)
        self.code.connect("changed", lambda *_: self._check())
        self.add(self.code)
        self.state = Gtk.Image(icon_name="emblem-ok-symbolic", visible=False)
        self.state.add_css_class("success")
        self.code.add_suffix(self.state)
        self.account = None
        self.set_account(account)

    def set_account(self, account):
        """Redraw the QR code for a (new) user name."""
        account = account or "user"
        if account == self.account:
            return
        self.account = account
        child = self.qr_box.get_first_child()
        if child:
            self.qr_box.remove(child)
        self.qr_box.append(QrCode(totp.uri(self.secret, account)))
        self.key.set_subtitle(" ".join(self.secret[i:i + 4] for i in range(0, len(self.secret), 4)))

    def _check(self):
        """Show a tick when the code is right."""
        self.state.set_visible(self.confirmed())

    def confirmed(self):
        """True if the code typed matches (the app was set up correctly)."""
        return totp.verify(self.secret, self.code.get_text()) is not None


class UsersGroup(Adw.PreferencesGroup):
    """The list of portal users, with Add User; clicking one opens its editor."""

    def __init__(self, dlg):
        """dlg: the Remote Access dialog (for pages and the window)."""
        super().__init__(title="Portal users",
                         description="The people who can sign in to the web portal, and what each of them may do. "
                                     "Your password is asked for every change.")
        self.dlg = dlg
        self.win = dlg.win
        self.perms = {}
        self.rows = []
        add = Gtk.Button(icon_name="list-add-symbolic", tooltip_text="Add a user", valign=Gtk.Align.CENTER)
        add.add_css_class("flat")
        add.connect("clicked", lambda *_: self.edit(None))
        self.add_btn = add
        add.set_sensitive(False)
        self.set_header_suffix(add)
        self.reload()

    def server_names(self):
        """Server id -> name, for the servers this app shows."""
        return {sid: c.cfg["name"] for sid, c in self.win.ctrls.items()}

    def reload(self):
        """Ask the service for the list again."""
        self.win.client.call("users.list", {}, self._loaded)

    def _loaded(self, ok, res):
        """Show the list (or why it can't be shown)."""
        for r in self.rows:
            self.remove(r)
        self.rows = []
        if not ok:
            text = ("Update the background service first (above) to manage portal users."
                    if "Unknown action" in str(res) else str(res))
            self._add(Adw.ActionRow(title=text))
            return
        self.perms = res["perms"]
        self.users = res["users"]
        self.add_btn.set_sensitive(True)
        if not self.users:
            self._add(Adw.ActionRow(title="No users yet", subtitle="Add the first one with the + button."))
        names = self.server_names()
        for u in self.users:
            row = Adw.ActionRow(title=u["name"], subtitle=perm_summary(u, names), activatable=True)
            row.set_use_markup(False)
            row.add_prefix(Gtk.Image(icon_name="avatar-default-symbolic"))
            for flag, text, css in ((u["disabled"], "Off", "dim-label"), (u["locked"], "Locked out", "error"),
                                    (not u["totp_set"], "No authenticator yet", "warning")):
                if flag:
                    lab = Gtk.Label(label=text, valign=Gtk.Align.CENTER)
                    lab.add_css_class(css)
                    lab.add_css_class("caption")
                    row.add_suffix(lab)
            row.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
            row.connect("activated", lambda _r, u=u: self.edit(u))
            self._add(row)

    def _add(self, row):
        """Add a row and remember it (to clear the list later)."""
        self.add(row)
        self.rows.append(row)

    def edit(self, user):
        """Open the editor for a user (None: a new one)."""
        UserEditor(self, user).show()


class UserEditor:
    """The page for adding or changing a user."""

    def __init__(self, group, user):
        """group: the UsersGroup; user: the user (as users.list gives it), or None for a new one."""
        self.group = group
        self.dlg = group.dlg
        self.user = user
        self.new = user is None
        self.perm_rows = {}
        self.server_rows = {}

    # ---- building the page ----------------------------------------------------------
    def show(self):
        """Build the page and show it."""
        u = self.user or {"name": "", "perms": ["view", "power"], "servers": None, "commands": None,
                          "disabled": False, "locked": False, "totp_set": False}
        page = Adw.PreferencesPage()

        acc = Adw.PreferencesGroup(title="Account")
        if self.new:
            self.name = Adw.EntryRow(title="User name")
            self.name.connect("changed", lambda *_: self._name_changed())
            acc.add(self.name)
            self.pw = Adw.PasswordEntryRow(title="Password")
            self.pw2 = Adw.PasswordEntryRow(title="Password again")
            acc.add(self.pw)
            acc.add(self.pw2)
            acc.set_description(f"The password needs at least {U.MIN_PASSWORD} characters. A short sentence is "
                                "easy to remember and hard to guess.")
        else:
            info = Adw.ActionRow(title=u["name"], subtitle=f"Added by {u.get('created_by') or '?'} "
                                 f"{_when(u.get('created'))}. Last signed in: {_when(u.get('last_login'))}.")
            info.set_use_markup(False)
            acc.add(info)
            self.enabled = Adw.SwitchRow(title="Can sign in", subtitle="Turn off to stop this person signing in "
                                         "without removing them. They're signed out at once.", active=not u["disabled"])
            acc.add(self.enabled)
            if u["locked"]:
                acc.add(self._button_row("Locked out after too many wrong tries", "Unlock",
                                         lambda: self._change("users.unlock", {}, "Unlocked.")))
            acc.add(self._button_row("Password", "Change…", self._change_password))
            acc.add(self._button_row("Authenticator app", "Reset…", self._reset_totp,
                                     "Set up" if u["totp_set"] else "Not set up yet: they'll set it up when they "
                                     "first sign in."))
        page.add(acc)

        if self.new:
            self.setup_now = Adw.SwitchRow(title="Set up their authenticator app now", active=True,
                                           subtitle="Off: they set it up the first time they sign in. Do that only "
                                                    "if you give them the password yourself.")
            g = Adw.PreferencesGroup()
            g.add(self.setup_now)
            page.add(g)
            self.totp = TotpSetup("user")
            self.setup_now.bind_property("active", self.totp, "visible", GObject.BindingFlags.SYNC_CREATE)
            page.add(self.totp)

        for title, keys in PERM_GROUPS:
            g = Adw.PreferencesGroup(title=title)
            for k in keys:
                if k not in self.group.perms:
                    continue
                title, desc = PERM_TITLES.get(k, k), self.group.perms[k]
                if desc.lower().startswith(title.lower()):      # only what the title doesn't say
                    desc = desc[len(title):].strip(" ()")
                    desc = desc[:1].upper() + desc[1:]
                row = Adw.SwitchRow(title=title, subtitle=desc, active=k in u["perms"])
                row.set_use_markup(False)
                self.perm_rows[k] = row
                g.add(row)
            page.add(g)

        # which commands
        self.any_cmd = Adw.SwitchRow(title="Any command", active=u["commands"] is None,
                                     subtitle="Off: only the commands listed below.")
        self.cmds = Adw.EntryRow(title="Allowed commands (separated by spaces or commas)",
                                 text=" ".join(u["commands"] or ["say", "list", "tell"]))
        self.cmd_note = Adw.ActionRow(subtitle="Allowing execute, function or schedule lets them run every other "
                                      "command as well, so leave those out of a limited list.")
        self.cmd_note.set_subtitle_lines(0)
        cg = Adw.PreferencesGroup(title="Console commands")
        for w in (self.any_cmd, self.cmds, self.cmd_note):
            cg.add(w)
        page.add(cg)
        self.cmd_box = cg

        # which servers
        sg = Adw.PreferencesGroup(title="Servers they can use")
        self.all_servers = Adw.SwitchRow(title="All servers", subtitle="Including servers set up later.",
                                         active=u["servers"] is None)
        sg.add(self.all_servers)
        for sid, name in self.group.server_names().items():
            row = Adw.SwitchRow(title=name, active=u["servers"] is None or sid in u["servers"])
            row.set_use_markup(False)
            self.server_rows[sid] = row
            sg.add(row)
        page.add(sg)

        if not self.new:
            dg = Adw.PreferencesGroup()
            dg.add(self._button_row(f"Remove {u['name']}", "Remove…", self._delete, destructive=True))
            page.add(dg)

        for w in [self.any_cmd, self.all_servers] + list(self.perm_rows.values()):
            w.connect("notify::active", lambda *_: self._update())
        self._update()

        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        self.save_btn = Gtk.Button(label="Add" if self.new else "Save")
        self.save_btn.add_css_class("suggested-action")
        self.save_btn.connect("clicked", lambda *_: self._save())
        hb.pack_end(self.save_btn)
        tv.add_top_bar(hb)
        tv.set_content(page)
        self.page = Adw.NavigationPage(title="New User" if self.new else u["name"], child=tv)
        self.dlg.nav.push(self.page)

    def _button_row(self, title, label, fn, subtitle=None, destructive=False):
        """A row with a button at its end."""
        row = Adw.ActionRow(title=title, subtitle=subtitle or "")
        row.set_use_markup(False)
        b = Gtk.Button(label=label, valign=Gtk.Align.CENTER)
        if destructive:
            b.add_css_class("destructive-action")
        b.connect("clicked", lambda *_: fn())
        row.add_suffix(b)
        return row

    def _name_changed(self):
        """Show the new name in the authenticator app's QR code."""
        self.totp.set_account(self.name.get_text().strip())

    def _update(self):
        """Show or hide what depends on the switches."""
        on = self.perm_rows.get("command") and self.perm_rows["command"].get_active()
        self.cmd_box.set_visible(bool(on))
        self.cmds.set_visible(not self.any_cmd.get_active())
        self.cmd_note.set_visible(not self.any_cmd.get_active())
        for r in self.server_rows.values():
            r.set_visible(not self.all_servers.get_active())

    # ---- reading the page -----------------------------------------------------------
    def grants(self):
        """perms, servers and commands as chosen (ValueError with a message if incomplete)."""
        perms = ["view"] + [k for k, r in self.perm_rows.items() if r.get_active()]
        servers = None if self.all_servers.get_active() else [s for s, r in self.server_rows.items() if r.get_active()]
        if servers == []:
            raise ValueError("Choose at least one server, or All servers.")
        commands = None
        if "command" in perms and not self.any_cmd.get_active():
            commands = [c for c in self.cmds.get_text().replace(",", " ").split() if c]
            if not commands:
                raise ValueError("List the commands they may send, or turn on Any command.")
        return {"perms": perms, "servers": servers, "commands": commands}

    def _save(self):
        """Check the page, then make the change (asks for the password)."""
        try:
            params = self.grants()
        except ValueError as e:
            return self.dlg.win.toast(str(e))
        if self.new:
            name, pw = self.name.get_text().strip(), self.pw.get_text()
            if not U.NAME_RE.fullmatch(name):
                return self.dlg.win.toast("A user name is 1 to 32 letters, digits, dots, dashes or underscores.")
            problem = U.password_problem(name, pw)
            if problem:
                return self.dlg.win.toast(problem)
            if pw != self.pw2.get_text():
                return self.dlg.win.toast("The two passwords aren't the same.")
            params.update(name=name, password=pw)
            if self.setup_now.get_active():
                if not self.totp.confirmed():
                    return self.dlg.win.toast("Type the code the authenticator app shows, to check it's set up.")
                params["totp_secret"] = self.totp.secret
            return self._call("users.create", params, f"{name} was added.")
        params["disabled"] = not self.enabled.get_active()
        self._call("users.update", dict(params, name=self.user["name"]), "Saved.")

    # ---- making changes ---------------------------------------------------------------
    def _call(self, call, params, done_text, close=True):
        """Make a change through the helper; on success, reload the list and go back."""
        self.save_btn.set_sensitive(False)

        def done(ok, res):
            """Show how it went."""
            self.save_btn.set_sensitive(True)
            if not ok:
                return self.dlg.win.toast("Cancelled: nothing was changed." if res is None else str(res))
            self.dlg.win.toast(done_text)
            self.group.reload()
            if close:
                self.dlg.nav.pop_to_page(self.dlg.nav.get_previous_page(self.page) or self.page)
        admin_call(call, params, done)

    def _change(self, call, params, done_text):
        """A change to this user (their name added to params)."""
        self._call(call, dict(params, name=self.user["name"]), done_text)

    def _change_password(self):
        """Ask for a new password, then set it."""
        d = Adw.AlertDialog.new(f"New password for {self.user['name']}",
                                f"At least {U.MIN_PASSWORD} characters. They'll be signed out everywhere.")
        box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        box.add_css_class("boxed-list")
        p1, p2 = Adw.PasswordEntryRow(title="New password"), Adw.PasswordEntryRow(title="New password again")
        box.append(p1)
        box.append(p2)
        d.set_extra_child(box)
        d.add_response("cancel", "Cancel")
        d.add_response("ok", "Change Password")
        d.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
        d.set_close_response("cancel")

        def resp(_d, r):
            """Check and change."""
            if r != "ok":
                return
            pw = p1.get_text()
            problem = U.password_problem(self.user["name"], pw) or (
                "The two passwords aren't the same." if pw != p2.get_text() else None)
            if problem:
                return self.dlg.win.toast(problem)
            self._change("users.set_password", {"password": pw}, "The password was changed.")
        d.connect("response", resp)
        d.present(self.dlg)

    def _reset_totp(self):
        """Set up the authenticator app again: now (scan a new code) or at the next sign-in."""
        tv = Adw.ToolbarView()
        hb = Adw.HeaderBar()
        tv.add_top_bar(hb)
        page = Adw.PreferencesPage()
        intro = Adw.PreferencesGroup(description="Use this if they've lost or replaced their phone. The old "
                                     "codes stop working and they're signed out everywhere.")
        later = self._button_row("Let them set it up at their next sign-in", "Reset", lambda: self._call(
            "users.reset_totp", {"name": self.user["name"]}, "They'll set up the app when they next sign in.",
            close=True), "Only if nobody else knows their password.")
        intro.add(later)
        page.add(intro)
        setup = TotpSetup(self.user["name"])
        page.add(setup)
        b = Gtk.Button(label="Use This App")
        b.add_css_class("suggested-action")

        def use():
            """Save the new secret once the code checks out."""
            if not setup.confirmed():
                return self.dlg.win.toast("Type the code the authenticator app shows, to check it's set up.")
            self._call("users.reset_totp", {"name": self.user["name"], "totp_secret": setup.secret},
                       "The new authenticator app is set up.")
        b.connect("clicked", lambda *_: use())
        hb.pack_end(b)
        tv.set_content(page)
        sub = Adw.NavigationPage(title="Authenticator App", child=tv)
        self.dlg.nav.push(sub)

    def _delete(self):
        """Ask, then remove the user."""
        name = self.user["name"]
        d = Adw.AlertDialog.new(f"Remove {name}?", "They won't be able to sign in any more, and are signed out "
                                "at once. The activity log keeps what they did.")
        d.add_response("cancel", "Cancel")
        d.add_response("ok", "Remove")
        d.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE)
        d.set_close_response("cancel")
        d.connect("response", lambda _d, r: r == "ok" and self._change("users.delete", {}, f"{name} was removed."))
        d.present(self.dlg)


class ActivityPage:
    """The activity log: newest first, with Show Older."""

    def __init__(self, dlg):
        """dlg: the Remote Access dialog."""
        self.dlg = dlg
        self.win = dlg.win
        self.oldest = None
        self.page = Adw.PreferencesPage()
        self.group = Adw.PreferencesGroup(description="Changes made from the app and the portal, and sign-ins.")
        self.page.add(self.group)
        more = Adw.PreferencesGroup()
        self.more = Gtk.Button(label="Show Older", halign=Gtk.Align.CENTER, visible=False)
        self.more.add_css_class("pill")
        self.more.connect("clicked", lambda *_: self.load())
        more.add(self.more)
        self.page.add(more)
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        tv.set_content(self.page)
        dlg.nav.push(Adw.NavigationPage(title="Activity", child=tv))
        self.load()

    def load(self):
        """Get the next lot of entries."""
        p = {"limit": 100}
        if self.oldest is not None:
            p["before"] = self.oldest
        self.win.client.call("audit.list", p, self._loaded)

    def _loaded(self, ok, res):
        """Add the entries."""
        if not ok:
            return self.group.add(Adw.ActionRow(title=str(res)))
        names = {sid: c.cfg["name"] for sid, c in self.win.ctrls.items()}
        if not res and self.oldest is None:
            self.group.add(Adw.ActionRow(title="Nothing yet"))
        for e in res:
            what = ACTION_TEXT.get(e.get("what"), e.get("what"))
            detail = describe(e)
            server = names.get(e.get("server"), "a removed server") if e.get("server") else ""
            title = f"{what}{' — ' + server if server else ''}{': ' + detail if detail else ''}"
            sub = f"{_when(e.get('t'))} · {e.get('who', '?')}" + (f" · from {e['ip']}" if e.get("ip") else "")
            if not e.get("ok", True):
                sub += f" · didn't work: {e.get('error', '')}"
            row = Adw.ActionRow(title=title, subtitle=sub)
            row.set_use_markup(False)
            row.set_title_lines(2)
            row.set_subtitle_lines(3)
            icon = Gtk.Image(icon_name="emblem-ok-symbolic" if e.get("ok", True) else "dialog-error-symbolic")
            icon.add_css_class("success" if e.get("ok", True) else "error")
            row.add_prefix(icon)
            self.group.add(row)
            self.oldest = e.get("t")
        self.more.set_visible(len(res) >= 100)


def describe(e):
    """The interesting part of an entry's details, in a few words."""
    p = e.get("params") or {}
    what = e.get("what", "")
    if what == "server.send":
        return p.get("command", "")
    if what == "server.cfg.set":
        return f"{p.get('key')} = {p.get('value')}"
    if what == "server.props.save":
        return ", ".join(f"{k} = {v}" for k, v in (p.get("changes") or {}).items())[:200]
    if what.startswith("users.") or what.startswith("login") or what == "logout":
        return p.get("name", "")
    if what.startswith("backups."):
        return p.get("file", "")
    if what == "server.create":
        return p.get("name", "")
    return ""
