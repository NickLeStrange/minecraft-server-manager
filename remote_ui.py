# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 NickLeStrange
"""The "Remote Access" dialog: sets up (or removes) what remote access needs.

Remote access means the servers run in a system-wide background service as their own user
(mcserver), so the web portal can reach them even when nobody is logged in, and could never
reach your own files. The set-up itself is done by system.py as root, through pkexec, so it asks
for the system password, every time. This dialog explains what will happen, runs it and shows
its progress (system.py prints "STEP n/N: …" lines, then "DONE: …" or "FAILED: …").

Once it's set up, the dialog shows the service's state, offers to update it when the app has
been updated, and to remove remote access (the servers go back to your home folder).
"""

import os
import shutil
import subprocess
import sys
import tempfile

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk, Pango  # noqa: E402

import client  # noqa: E402
import core  # noqa: E402
import service  # noqa: E402
import users_ui  # noqa: E402
from core import State  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
HELPER = "/opt/mc-server-manager/mcsm-admin"
PKEXEC_CANCELLED = (126, 127)     # the password dialog was closed, or the password refused
PORTAL_FILE = "/etc/mc-server-manager/portal.json"
PORTAL_CA = "/etc/mc-server-manager/portal-ca.crt"


def _portal_config():
    """The portal's settings ({"enabled", "port", "names"}), or {}."""
    import json
    try:
        with open(PORTAL_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _source():
    """(kind, source) of this copy of the app, for system.py: the AppImage file, or this folder."""
    img = os.environ.get("APPIMAGE")
    if img and os.path.isfile(img):
        return "appimage", img
    return "source", HERE


def _row(title, subtitle, icon=None):
    """A plain information row."""
    r = Adw.ActionRow(title=title, subtitle=subtitle)
    r.set_use_markup(False)
    r.set_subtitle_lines(0)
    if icon:
        r.add_prefix(Gtk.Image(icon_name=icon))
    return r


class RemoteAccessDialog(Adw.Dialog):
    """See the module text."""

    def __init__(self, win):
        """win: the main window."""
        super().__init__(title="Remote Access", content_width=620, content_height=720)
        self.win = win
        self.nav = Adw.NavigationView()
        self.set_child(self.nav)
        self._proc = None
        if client.system_mode():
            self._installed_page()
        else:
            self._setup_page()

    # ---- not set up yet ---------------------------------------------------------
    def _setup_page(self):
        """What setting up does, and the button to do it."""
        page = Adw.PreferencesPage()
        intro = Adw.PreferencesGroup(
            description="Remote access will let you manage your servers from a web browser on another computer, "
                        "tablet or phone in your home. It stays switched off until you turn it on. First this "
                        "computer has to be prepared, which needs your password.")
        page.add(intro)

        g = Adw.PreferencesGroup(title="What setting up does")
        g.add(_row("Creates a system user called mcserver",
                   "Your servers then run as this user instead of as you, so the web portal could never reach your "
                   "own files. It can't log in and has no password.", "system-users-symbolic"))
        g.add(_row("Installs the background service in /opt/mc-server-manager",
                   "It starts with the computer, so the portal can reach your servers even when you're not logged "
                   "in. It's locked down: it can only change its own folder.", "system-run-symbolic"))
        self.move_row = _row("Moves your servers to /var/lib/mc-server-manager/servers", "Working out the sizes…",
                             "folder-symbolic")
        g.add(self.move_row)
        g.add(_row("Installs Caddy from its official website",
                   "The web server that will show the portal over a secure (HTTPS) connection. It stays switched "
                   "off until you turn the portal on. Works on Ubuntu, Debian, Fedora, RHEL and openSUSE "
                   "Tumbleweed.", "network-server-symbolic"))
        page.add(g)

        self.note = Adw.PreferencesGroup()
        page.add(self.note)
        bg = Adw.PreferencesGroup()
        self.go = Gtk.Button(label="Set Up Remote Access…", halign=Gtk.Align.CENTER)
        self.go.add_css_class("suggested-action")
        self.go.add_css_class("pill")
        self.go.set_sensitive(False)
        self.go.connect("clicked", lambda *_: self._confirm_setup())
        bg.add(self.go)
        page.add(bg)
        self._push(page, "Remote Access")
        core.run_async(self._check, self._checked, lambda e: self._checked({"error": str(e)}))

    def _check(self):
        """In the background: ask system.py (as you, no password) what it would move."""
        import json
        p = subprocess.run([sys.executable, "-I", os.path.join(HERE, "system.py"), "check"],
                           capture_output=True, text=True, timeout=120, env=core.host_env())
        return json.loads(p.stdout)

    def _checked(self, plan):
        """Show the servers that will move, and whether setting up can start now."""
        if "error" in plan:
            self.move_row.set_subtitle(f"Couldn't check the servers: {plan['error']}")
            return
        lines = [f"• {s['name']}: {core.fmt_bytes(s['bytes'])}, from {s['from']}" for s in plan["servers"]]
        need = sum(s["bytes"] for s in plan["servers"])
        self.move_row.set_subtitle(
            "Every file is checked after copying, and the originals are deleted only once the servers work in "
            "their new place. You keep full access to them, and ☰ → Open Server Folder still works.\n"
            + ("\n".join(lines) if lines else "• No servers yet.")
            + f"\n{core.fmt_bytes(need)} to copy, {core.fmt_bytes(plan['free'])} free.")
        problems = []
        running = [c.cfg["name"] for c in self.win.ctrls.values() if c.running or c.state == State.BUSY]
        if running:
            problems.append(f"Stop these servers first: {', '.join(running)}.")
        if need + 500 * 1048576 > plan["free"]:
            problems.append("There isn't enough free disk space to copy the servers.")
        if not shutil.which("pkexec"):
            problems.append("pkexec is missing, so the app can't ask for your password (install polkit).")
        notes = []
        if not plan.get("caddy_auto") and not plan["caddy"]:
            notes.append(f"Caddy, which the web portal needs, can't be installed automatically: "
                         f"{plan.get('caddy_why') or 'this system is not supported.'} Install it from "
                         "caddyserver.com/docs/install before turning the portal on. Everything else will be set up.")
        for p in problems + notes:
            self.note.add(_row(p, "", "dialog-warning-symbolic"))
        blocking = problems
        self.go.set_sensitive(not blocking)

    def _confirm_setup(self):
        """Last question before asking for the password."""
        d = Adw.AlertDialog.new("Set up remote access?",
                                "Your servers will be moved and from then on run as the mcserver user. "
                                "You'll be asked for your password. This takes a few minutes.")
        d.add_response("cancel", "Cancel")
        d.add_response("ok", "Set Up")
        d.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
        d.set_close_response("cancel")
        d.connect("response", lambda _d, r: r == "ok" and self._start_setup())
        d.present(self)

    def _start_setup(self):
        """Stop the app's own background service (its servers are stopped) and run system.py."""
        try:
            if self.win.client.call_sync("service.stop") is not True:
                return self.win.toast("Stop all the servers first.")
        except client.ServiceError as e:
            return self.win.toast(str(e))
        self.win._switching = True
        self.win.client.close()
        # root can't read inside the mounted AppImage: hand it a copy of system.py
        cache = os.path.join(GLib.get_user_cache_dir(), "mc-server-manager")
        os.makedirs(cache, mode=0o700, exist_ok=True)
        stage = tempfile.mkdtemp(prefix="setup-", dir=cache)
        shutil.copy(os.path.join(HERE, "system.py"), stage)
        kind, src = _source()
        self._run(["pkexec", "/usr/bin/python3", "-I", os.path.join(stage, "system.py"), "install",
                   "--kind", kind, "--source", src], "Setting Up Remote Access", cleanup=stage)

    # ---- set up -----------------------------------------------------------------
    def _installed_page(self):
        """The service's state, and update / remove."""
        info = service.install_info() or {}
        page = Adw.PreferencesPage()
        g = Adw.PreferencesGroup(title="Background service")
        g.add(_row("Your servers run as the system user mcserver",
                   f"In /var/lib/mc-server-manager/servers. Set up by {', '.join(info.get('owner_names', []))} "
                   f"on {info.get('installed', '?').replace('T', ' at ')}.", "emblem-ok-symbolic"))
        outdated = self.win.client.outdated
        up = _row("Up to date" if not outdated else "An update is ready",
                  "The service runs the same version as this app." if not outdated else
                  "This app is newer than the background service. Updating restarts the service: running servers "
                  "are stopped safely, and you start them again afterwards.",
                  "software-update-available-symbolic" if outdated else "emblem-default-symbolic")
        if outdated:
            b = Gtk.Button(label="Update…", valign=Gtk.Align.CENTER)
            b.add_css_class("suggested-action")
            b.connect("clicked", lambda *_: self._confirm_update())
            up.add_suffix(b)
        g.add(up)
        page.add(g)

        page.add(self._portal_group(outdated))

        page.add(users_ui.UsersGroup(self))
        a = Adw.PreferencesGroup()
        act = Adw.ActionRow(title="Activity", subtitle="Who changed what, and when", activatable=True)
        act.add_prefix(Gtk.Image(icon_name="document-open-recent-symbolic"))
        act.add_suffix(Gtk.Image(icon_name="go-next-symbolic"))
        act.connect("activated", lambda *_: users_ui.ActivityPage(self))
        a.add(act)
        page.add(a)

        r = Adw.PreferencesGroup(title="Remove remote access")
        rr = _row("Put everything back as it was",
                  "Your servers move back to MinecraftServers in your home folder and run as you again. The mcserver "
                  "user, the service and Caddy (if the set-up installed it) are removed.", "edit-undo-symbolic")
        rb = Gtk.Button(label="Remove…", valign=Gtk.Align.CENTER)
        rb.add_css_class("destructive-action")
        rb.connect("clicked", lambda *_: self._confirm_remove())
        rr.add_suffix(rb)
        r.add(rr)
        page.add(r)
        self._push(page, "Remote Access")

    # ---- the web portal ------------------------------------------------------------
    def _portal_group(self, outdated):
        """The portal's state, its addresses, and turning it on or off."""
        cfg = _portal_config()
        p = Adw.PreferencesGroup(title="Web portal")
        if cfg.get("enabled"):
            port = cfg.get("port", 8443)
            names = cfg.get("names") or []
            shown = [n for n in names if n != "localhost"]
            st = _row("On", "Open one of these addresses in a web browser on a device in your home:\n"
                      + "\n".join(f"https://{n}:{port}" for n in shown), "network-wireless-symbolic")
            st.set_subtitle_selectable(True)
            off = Gtk.Button(label="Turn Off…", valign=Gtk.Align.CENTER)
            off.connect("clicked", lambda *_: self._confirm_portal_off())
            st.add_suffix(off)
            p.add(st)
            cert = _row("The portal's certificate",
                        "Install this file once on each phone, tablet or computer you'll use, so its browser trusts "
                        "the portal (otherwise it shows a warning). The user guide explains how for each kind of "
                        "device.", "security-high-symbolic")
            b = Gtk.Button(label="Save…", valign=Gtk.Align.CENTER, sensitive=os.path.exists(PORTAL_CA))
            b.connect("clicked", lambda *_: self._save_cert())
            cert.add_suffix(b)
            p.add(cert)
            again = _row("Addresses changed?", "If this computer got a new address on your network, refresh them. "
                         f"The name {shown[0] if shown else 'name.local'} keeps working either way.",
                         "view-refresh-symbolic")
            rb = Gtk.Button(label="Refresh…", valign=Gtk.Align.CENTER)
            rb.connect("clicked", lambda *_: self._portal_on(port))
            again.add_suffix(rb)
            p.add(again)
        else:
            st = _row("Off", "When it's on, the people you add below can look after the servers from a web browser "
                      "on your home network, with their password and authenticator app.", "network-offline-symbolic")
            on = Gtk.Button(label="Turn On…", valign=Gtk.Align.CENTER, sensitive=not outdated)
            on.add_css_class("suggested-action")
            on.connect("clicked", lambda *_: self._confirm_portal_on(cfg.get("port", 8443)))
            st.add_suffix(on)
            p.add(st)
            if outdated:
                p.add(_row("Update the background service first (above).", "", "dialog-information-symbolic"))
        return p

    def _confirm_portal_on(self, port):
        """Ask (with the port), then turn the portal on."""
        d = Adw.AlertDialog.new("Turn the web portal on?",
                                "Caddy starts showing the portal on your home network only; devices elsewhere are "
                                "turned away. You'll be asked for your password.")
        spin = Adw.SpinRow.new_with_range(1024, 65535, 1)
        spin.set_title("Port")
        spin.set_value(port)
        box = Gtk.ListBox(selection_mode=Gtk.SelectionMode.NONE)
        box.add_css_class("boxed-list")
        box.append(spin)
        d.set_extra_child(box)
        d.add_response("cancel", "Cancel")
        d.add_response("ok", "Turn On")
        d.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
        d.set_close_response("cancel")
        d.connect("response", lambda _d, r: r == "ok" and self._portal_on(int(spin.get_value())))
        d.present(self)

    def _portal_on(self, port):
        """Run the helper's portal-on."""
        self._run(["pkexec", HELPER, "portal-on", "--port", str(port)], "Turning the Portal On", restart=False)

    def _confirm_portal_off(self):
        """Ask, then turn the portal off."""
        d = Adw.AlertDialog.new("Turn the web portal off?", "Everyone signed in is signed out, and Caddy stops. "
                                "You'll be asked for your password.")
        d.add_response("cancel", "Cancel")
        d.add_response("ok", "Turn Off")
        d.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE)
        d.set_close_response("cancel")
        d.connect("response", lambda _d, r: r == "ok" and self._run(["pkexec", HELPER, "portal-off"],
                                                                    "Turning the Portal Off", restart=False))
        d.present(self)

    def _save_cert(self):
        """Save Caddy's root certificate where the owner chooses."""
        fd = Gtk.FileDialog(title="Save the Portal's Certificate", initial_name="overworldly-portal.crt")

        def done(dlg, res):
            """Copy it there."""
            try:
                f = dlg.save_finish(res)
            except GLib.Error:
                return
            try:
                shutil.copyfile(PORTAL_CA, f.get_path())
                self.win.toast("Saved. Now install it on your devices (see the user guide).")
            except OSError as e:
                self.win.toast(f"Couldn't save it: {e}")
        fd.save(self.win, None, done)

    def _confirm_update(self):
        """Ask, then update the system service to this app's version."""
        running = [c.cfg["name"] for c in self.win.ctrls.values() if c.running]
        body = "You'll be asked for your password."
        if running:
            body = f"These servers will be stopped safely: {', '.join(running)}. " + body
        d = Adw.AlertDialog.new("Update the background service?", body)
        d.add_response("cancel", "Cancel")
        d.add_response("ok", "Update")
        d.set_response_appearance("ok", Adw.ResponseAppearance.SUGGESTED)
        d.set_close_response("cancel")

        def go():
            """Run the update."""
            kind, src = _source()
            self.win._switching = True
            self._run(["pkexec", HELPER, "update", "--kind", kind, "--source", src], "Updating")
        d.connect("response", lambda _d, r: r == "ok" and go())
        d.present(self)

    def _confirm_remove(self):
        """Ask, then remove remote access."""
        running = [c.cfg["name"] for c in self.win.ctrls.values() if c.running or c.state == State.BUSY]
        if running:
            return self.win.toast(f"Stop these servers first: {', '.join(running)}.")
        d = Adw.AlertDialog.new("Remove remote access?",
                                "Your servers will be moved back to your home folder (every file is checked first). "
                                "You'll be asked for your password.")
        d.add_response("cancel", "Cancel")
        d.add_response("ok", "Remove")
        d.set_response_appearance("ok", Adw.ResponseAppearance.DESTRUCTIVE)
        d.set_close_response("cancel")

        def go():
            """Run the removal."""
            self.win._switching = True
            self.win.client.close()
            self._run(["pkexec", HELPER, "uninstall"], "Removing Remote Access")
        d.connect("response", lambda _d, r: r == "ok" and go())
        d.present(self)

    # ---- running system.py ------------------------------------------------------
    def _push(self, page, title):
        """Show a page (with a header bar)."""
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar())
        tv.set_content(page)
        self.nav.push(Adw.NavigationPage(title=title, child=tv))

    def _run(self, cmd, title, cleanup=None, restart=True):
        """Run system.py through pkexec and show its progress. When it's done (or fails), the app
        restarts to connect to whichever service now has the servers (restart=False: the dialog
        just shows the new state)."""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12, margin_top=18, margin_bottom=18,
                      margin_start=18, margin_end=18)
        self.step = Gtk.Label(label="Waiting for your password…", xalign=0, wrap=True)
        self.step.add_css_class("title-4")
        box.append(self.step)
        self.bar = Gtk.ProgressBar()
        box.append(self.bar)
        sw = Gtk.ScrolledWindow(vexpand=True)
        self.log = Gtk.TextView(editable=False, monospace=True, wrap_mode=Gtk.WrapMode.WORD_CHAR, cursor_visible=False)
        sw.set_child(self.log)
        box.append(sw)
        self.finish_btn = Gtk.Button(label="Restart the App" if restart else "Done", halign=Gtk.Align.CENTER,
                                     sensitive=False)
        self.finish_btn.add_css_class("pill")
        self.finish_btn.connect("clicked", lambda *_: self._restart_app() if restart else self._reopen())
        box.append(self.finish_btn)
        tv = Adw.ToolbarView()
        tv.add_top_bar(Adw.HeaderBar(show_back_button=False, show_end_title_buttons=False))
        tv.set_content(box)
        self.nav.push(Adw.NavigationPage(title=title, child=tv, can_pop=False))
        self.set_can_close(False)
        self._result = None

        def work():
            """In the background: run it and pass each line on."""
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                                 stdin=subprocess.DEVNULL, env=core.host_env())
            for line in p.stdout:
                core.ui(self._line, line.rstrip("\n"))
            return p.wait()

        def done(code):
            """It finished: say how it went."""
            if cleanup:
                shutil.rmtree(cleanup, ignore_errors=True)
            self.set_can_close(True)
            self.finish_btn.set_sensitive(True)
            self.finish_btn.add_css_class("suggested-action")
            if code in PKEXEC_CANCELLED and self._result is None:
                self.step.set_text("Cancelled: the password wasn't given. Nothing was changed.")
            elif code != 0 and self._result is None:
                self.step.set_text(f"It stopped unexpectedly (exit code {code}). See the details below.")
            self.bar.set_fraction(1 if code == 0 else self.bar.get_fraction())

        core.run_async(work, done, lambda e: (self._line(f"FAILED: {e}"), done(1)))

    def _line(self, line):
        """One line from system.py."""
        buf = self.log.get_buffer()
        buf.insert(buf.get_end_iter(), line + "\n")
        self.log.scroll_to_iter(buf.get_end_iter(), 0, False, 0, 1)
        if line.startswith("STEP "):
            head, _, text = line[5:].partition(": ")
            try:
                n, total = map(int, head.split("/"))
                self.bar.set_fraction((n - 1) / total)
            except ValueError:
                pass
            self.step.set_text(text + "…")
        elif line.startswith("DONE: "):
            self._result = True
            self.step.set_text(line[6:])
        elif line.startswith("FAILED: "):
            self._result = False
            self.step.set_text("It didn't work: " + line[8:])

    def _reopen(self):
        """Show the dialog again from the start, with the new state."""
        self.close()
        RemoteAccessDialog(self.win).present(self.win)

    def _restart_app(self):
        """Start the app again, so it connects to the service that now has the servers."""
        os.execv(sys.executable, [sys.executable] + sys.argv)
